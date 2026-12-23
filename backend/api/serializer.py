from django.contrib.auth.models import User as DjangoUser
from django.conf import settings
from django.db import IntegrityError, transaction, connection
from django.db.models import Q
from rest_framework import serializers
from .models import Client, ClientSuccessor, ClientConversation, ClientChatMessage, Note, UserDetails, Team, TeamMember, Log, ClientPlatformLog, Asset, ClientAsset, RIB, ClientRIB, Wallet, ClientWallet, UsefulLink, ClientUsefulLink, Transaction, ProductCategory, Product, ProductAssetAllocation, ClientProduct, Position, PositionDeletionRecord, AppSettings, NewsPost, ClientVerificationConfig, ClientDocument, AppNotification
from .client_product_overrides import merge_serialized_product_with_overrides, normalize_overrides_incoming
from .text_variables import apply_to_product_dict
import uuid
from urllib.parse import urlparse, unquote, quote

COMPLETED_TRANSACTION_STATUSES = ('valide', 'cloture')

_TRANSFER_RESERVED_ENDPOINTS = frozenset({'solde', 'trading'})


def _transfer_endpoint_product_id(instance):
    """
    Product id carried by transfer_from/transfer_to.
    May differ from transaction.product_id when the FK was set on another leg of the transfer.
    """
    txn_type = (getattr(instance, 'type', None) or '').strip()
    if txn_type != 'transfert':
        return getattr(instance, 'product_id', None)
    to_id = (getattr(instance, 'transfer_to', None) or '').strip()
    from_id = (getattr(instance, 'transfer_from', None) or '').strip()
    if to_id and to_id.lower() not in _TRANSFER_RESERVED_ENDPOINTS:
        return to_id
    if from_id and from_id.lower() not in _TRANSFER_RESERVED_ENDPOINTS:
        return from_id
    return getattr(instance, 'product_id', None)


def _sync_auth_user_id_sequence_if_needed():
    """
    Ensure auth_user.id has a working sequence/default and it is past MAX(id).

    On some restored/white-label databases the serial sequence is missing or
    detached, so INSERT sends id=NULL and PostgreSQL raises a not-null error.
    """
    if connection.vendor != 'postgresql':
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                DO $$
                DECLARE
                    seq_name text;
                    max_id bigint;
                BEGIN
                    SELECT pg_get_serial_sequence('auth_user', 'id') INTO seq_name;
                    IF seq_name IS NULL THEN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_class
                            WHERE relkind = 'S' AND relname = 'auth_user_id_seq'
                        ) THEN
                            CREATE SEQUENCE auth_user_id_seq;
                        END IF;
                        seq_name := 'auth_user_id_seq';
                        EXECUTE 'ALTER TABLE auth_user ALTER COLUMN id SET DEFAULT nextval(''auth_user_id_seq'')';
                        BEGIN
                            EXECUTE 'ALTER SEQUENCE auth_user_id_seq OWNED BY auth_user.id';
                        EXCEPTION WHEN OTHERS THEN
                            NULL;
                        END;
                    END IF;
                    SELECT COALESCE(MAX(id), 0) INTO max_id FROM auth_user;
                    PERFORM setval(seq_name::regclass, GREATEST(max_id, 1), true);
                END $$;
                """
            )
    except Exception:
        pass


def _next_auth_user_id():
    """Allocate the next auth_user.id without relying on a (possibly missing) sequence."""
    table = DjangoUser._meta.db_table
    pk_column = DjangoUser._meta.pk.column
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT COALESCE(MAX({quote(pk_column)}), 0) FROM {quote(table)}"
        )
        next_id = int(cursor.fetchone()[0] or 0) + 1
    while DjangoUser.objects.filter(pk=next_id).exists():
        next_id += 1
    return next_id


def _create_auth_user(*, username, email, password, first_name, last_name):
    """Create a Django user even when auth_user_id_seq is missing or detached."""
    _sync_auth_user_id_sequence_if_needed()
    user = DjangoUser(
        username=username,
        email=email or '',
        first_name=first_name or '',
        last_name=last_name or '',
        is_staff=False,
        is_superuser=False,
        is_active=True,
    )
    user.pk = _next_auth_user_id()
    user.set_password(password)
    user.save()
    return user


def _get_media_base_url(request):
    """Return base URL for building absolute media proxy URLs. Prefer BACKEND_PUBLIC_URL in production."""
    base = getattr(settings, 'BACKEND_PUBLIC_URL', '') or ''
    if base:
        return base
    if request:
        return request.build_absolute_uri('/').rstrip('/')
    return ''


def build_media_proxy_url(storage_path: str, request=None) -> str:
    """Build proxy URL for a storage path. Use when S3/MinIO is configured."""
    if not storage_path:
        return ''
    base = _get_media_base_url(request)
    if base:
        return f"{base}/api/media/{quote(storage_path, safe='/')}/"
    if request:
        return request.build_absolute_uri(f"/api/media/{quote(storage_path, safe='/')}/")
    return ''


def _get_media_url_for_field(request, file_field):
    """Return URL for a FileField. Uses proxy when S3 is configured to avoid CORS/presigned issues with private buckets."""
    if not file_field:
        return None
    try:
        if getattr(settings, 'S3_CONFIGURED', False):
            # Always use proxy when S3 is configured - never return raw MinIO URLs (Access Denied on private bucket)
            path = file_field.name
            if path:
                proxy_path = quote(path, safe='/')
                base = _get_media_base_url(request)
                if base:
                    return f'{base}/api/media/{proxy_path}/'
                if request:
                    return request.build_absolute_uri(f'/api/media/{proxy_path}/')
        # Fallback: direct URL (for local storage only)
        url = file_field.url
        if url and (url.startswith('http://') or url.startswith('https://')):
            return url
        if request and url:
            return request.build_absolute_uri(url)
        return url
    except Exception:
        return None


def _get_media_url_for_storage_path(request, storage, storage_path: str):
    """Build a URL from a raw storage path, using proxy when S3 is enabled."""
    if not storage_path:
        return None
    try:
        if getattr(settings, 'S3_CONFIGURED', False):
            return build_media_proxy_url(storage_path, request=request)
        url = storage.url(storage_path)
        if url and (url.startswith('http://') or url.startswith('https://')):
            return url
        if request and url:
            return request.build_absolute_uri(url)
        return url
    except Exception:
        return None


def _find_shared_product_image_storage_path(product: Product):
    """
    Fallback lookup for shared buckets: detect image by product ID when DB field is empty.
    Supports common image extensions and upper/lower-case variants.
    """
    product_id = (str(getattr(product, 'id', '') or '')).strip()
    if not product_id:
        return None
    try:
        storage = product._meta.get_field('image').storage
    except Exception:
        return None

    extensions = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.svg')
    candidates = []
    for ext in extensions:
        candidates.append(f'products/{product_id}{ext}')
        candidates.append(f'products/{product_id}{ext.upper()}')

    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            if storage.exists(candidate):
                return candidate
        except Exception:
            continue
    return None


def _get_proxy_url_for_logo(request, logo_url):
    """Return proxy URL for asset logo. Our MinIO paths use storage proxy; external URLs use ?url= proxy."""
    if not logo_url or not isinstance(logo_url, str):
        return logo_url or ''
    logo_url = logo_url.strip()
    if not logo_url or not (logo_url.startswith('http://') or logo_url.startswith('https://')):
        return logo_url
    base = _get_media_base_url(request)
    if not base and not request:
        return logo_url
    try:
        def _parse_config_host(value: str) -> str:
            candidate = (value or '').strip()
            if not candidate:
                return ''
            if '://' not in candidate:
                candidate = f'https://{candidate}'
            parsed_candidate = urlparse(candidate)
            return (parsed_candidate.hostname or '').lower()

        parsed = urlparse(logo_url)
        host = (parsed.hostname or '').lower()
        raw_path = unquote((parsed.path or '').strip())
        path = raw_path.lstrip('/')

        bucket = (getattr(settings, 'AWS_STORAGE_BUCKET_NAME', '') or '').strip('/')
        endpoint = (getattr(settings, 'AWS_S3_ENDPOINT_URL', '') or '').strip()
        custom_domain = (getattr(settings, 'AWS_S3_CUSTOM_DOMAIN', '') or '').strip()

        endpoint_host = ''
        if endpoint:
            try:
                endpoint_host = _parse_config_host(endpoint)
            except Exception:
                endpoint_host = ''
        custom_domain_host = ''
        if custom_domain:
            custom_domain_host = _parse_config_host(custom_domain)

        known_storage_host = (
            (endpoint_host and host == endpoint_host)
            or (custom_domain_host and host == custom_domain_host)
            or ('minio' in host)
            or ('sslip.io' in host)
        )

        storage_path = ''
        if known_storage_host and path:
            if bucket and path.startswith(f'{bucket}/'):
                storage_path = path[len(bucket) + 1:].lstrip('/')
            else:
                # Legacy MinIO URLs can still contain bucket/object style paths even after migration.
                # Try known media roots first; fallback to removing one leading segment.
                media_roots = (
                    'assets/', 'products/', 'news/', 'useful_links/',
                    'app_settings/', 'client_documents/', 'client_profiles/',
                    'kyc/', 'successors/', 'user_profiles/',
                )
                for root in media_roots:
                    idx = path.find(root)
                    if idx != -1:
                        storage_path = path[idx:]
                        break
                if not storage_path and '/' in path:
                    storage_path = path.split('/', 1)[1]

        if storage_path:
            proxy_path = quote(storage_path, safe='/')
            if base:
                return f'{base}/api/media/{proxy_path}/'
            return request.build_absolute_uri(f'/api/media/{proxy_path}/')
        # External URLs: use ?url= proxy
        encoded = quote(logo_url, safe='')
        if base:
            return f'{base}/api/media/?url={encoded}'
        if request:
            return request.build_absolute_uri(f'/api/media/?url={encoded}')
    except Exception:
        return logo_url

def _allocate_user_details_id():
    existing = set(UserDetails.objects.values_list('id', flat=True))
    max_id = 0
    for id_val in existing:
        try:
            int_id = int(id_val)
            if int_id > max_id:
                max_id = int_id
        except (ValueError, TypeError):
            continue
    candidate = max_id + 1
    while str(candidate) in existing:
        candidate += 1
        if len(str(candidate)) > 12:
            while True:
                uid = uuid.uuid4().hex[:12]
                if uid not in existing:
                    return uid
    return str(candidate)


class UserSerializer(serializers.ModelSerializer):
    first_name = serializers.CharField(write_only=True, required=False, allow_blank=True)
    last_name = serializers.CharField(write_only=True, required=False, allow_blank=True)
    role = serializers.CharField(write_only=True, required=False, default='0')
    phone = serializers.CharField(write_only=True, required=False, allow_blank=True)
    teamId = serializers.CharField(write_only=True, required=False, allow_null=True, allow_blank=True)
    
    class Meta:
        model = DjangoUser
        fields = ['id', 'username', 'email', 'password', 'first_name', 'last_name', 'role', 'phone', 'teamId']
        extra_kwargs = {
            'password': {'write_only': True},
            'email': {'required': False, 'allow_blank': True},
            # Disable the default UniqueValidator; uniqueness is checked in validate() after email→username.
            'username': {'required': False, 'allow_blank': True, 'validators': []},
        }
    
    def validate_username(self, value):
        """Validate username: strip whitespace and check for case-insensitive duplicates."""
        if value:
            value = value.strip()
            if DjangoUser.objects.filter(username__iexact=value).exists():
                raise serializers.ValidationError("Cet identifiant est déjà utilisé.")
        return value
    
    def validate(self, data):
        """Use email as username if username is not provided."""
        email = data.get('email', '').strip() if data.get('email') else ''
        username = data.get('username', '').strip() if data.get('username') else ''

        if email:
            data['email'] = email
            data['username'] = email
            if DjangoUser.objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exists():
                raise serializers.ValidationError({"email": "Cet email est déjà utilisé par un autre utilisateur."})
        elif username:
            data['username'] = username
            if DjangoUser.objects.filter(Q(username__iexact=username) | Q(email__iexact=username)).exists():
                raise serializers.ValidationError({"username": "Cet identifiant est déjà utilisé."})
        else:
            raise serializers.ValidationError({"email": "L'email est requis."})
        
        return data

    def create(self, validated_data):
        first_name = validated_data.pop('first_name', '')
        last_name = validated_data.pop('last_name', '')
        role = validated_data.pop('role', '0')
        phone = validated_data.pop('phone', '')
        role = str(role)[:12] if role else '0'
        phone = (phone or '').strip()[:20]
        team_id = (validated_data.pop('teamId', None) or '').strip()
        if team_id.lower() in ('none', 'null'):
            team_id = ''
        
        username = (validated_data.get('username') or '').strip()
        email = (validated_data.get('email') or username).strip()
        last_error = None

        for attempt in range(3):
            try:
                with transaction.atomic():
                    user = _create_auth_user(
                        username=username,
                        email=email,
                        password=validated_data.get('password'),
                        first_name=first_name.strip() if first_name else '',
                        last_name=last_name.strip() if last_name else '',
                    )

                    user_details, created = UserDetails.objects.get_or_create(
                        django_user=user,
                        defaults={
                            'id': _allocate_user_details_id(),
                            'role': role,
                            'phone': phone,
                        }
                    )
                    if not created:
                        user_details.role = role
                        user_details.phone = phone
                        if not user_details.id:
                            user_details.id = _allocate_user_details_id()
                        user_details.save()

                    if team_id:
                        try:
                            team = Team.objects.get(id=team_id)
                            team_member_id = uuid.uuid4().hex[:12]
                            while TeamMember.objects.filter(id=team_member_id).exists():
                                team_member_id = uuid.uuid4().hex[:12]
                            TeamMember.objects.get_or_create(
                                user=user_details,
                                team=team,
                                defaults={'id': team_member_id}
                            )
                        except Team.DoesNotExist:
                            pass
                    return user
            except IntegrityError as exc:
                last_error = exc
                err = str(exc).lower()
                if 'username' in err or 'email' in err:
                    raise serializers.ValidationError({
                        "email": "Cet email est déjà utilisé par un autre utilisateur."
                    })
                _sync_auth_user_id_sequence_if_needed()
                continue

        raise serializers.ValidationError({
            "email": f"Impossible de créer l'utilisateur. ({last_error})"
        })

class NoteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Note
        fields = ['id', 'clientId', 'userId', 'text', 'created_at', 'updated_at']
        extra_kwargs = {
            'userId': {'read_only': True},
            'clientId': {'required': False, 'allow_null': True},
            'id': {'required': False}
        }

class ClientSerializer(serializers.ModelSerializer):
    firstName = serializers.SerializerMethodField()
    lastName = serializers.SerializerMethodField()
    fullName = serializers.SerializerMethodField()
    teamId = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    capital = serializers.SerializerMethodField()
    manager = serializers.SerializerMethodField()
    source = serializers.SerializerMethodField()
    
    class Meta:
        model = Client
        fields = '__all__'
        extra_kwargs = {
            'profile_photo': {'use_url': False},
            'identity_document': {'use_url': False},
            'identity_document_verso': {'use_url': False},
            'proof_of_address': {'use_url': False},
            'selfie_photo': {'use_url': False},
        }
    
    def get_firstName(self, obj):
        return obj.fname
    
    def get_lastName(self, obj):
        return obj.lname
    
    def get_fullName(self, obj):
        return f"{obj.fname} {obj.lname}".strip()
    
    def get_teamId(self, obj):
        return getattr(obj, 'team_id', None)
    
    def get_capital(self, obj):
        # Calculate invested capital from completed transactions
        # Use prefetched completed_transactions if available (from ClientView optimization)
        if hasattr(obj, 'completed_transactions'):
            transactions = obj.completed_transactions
        else:
            from .models import Transaction
            transactions = Transaction.objects.filter(
                client=obj,
                status__in=COMPLETED_TRANSACTION_STATUSES
            )
        
        # Prefetch stores a list; QuerySet has order_by. Handle both.
        ordered_txns = transactions.order_by('datetime') if hasattr(transactions, 'order_by') else sorted(transactions, key=lambda t: t.datetime)
        calculated_invested_capital = 0
        effective_currency = None
        for txn in ordered_txns:
            amount = float(txn.amount) if txn.amount else 0
            txn_ccy = (getattr(txn, 'amount_currency', None) or 'EUR').strip().upper()
            if txn.type == 'conversion':
                calculated_invested_capital = amount
                effective_currency = txn_ccy
                continue
            if effective_currency is None:
                effective_currency = txn_ccy
            if txn_ccy != effective_currency:
                continue
            if txn.type == 'depot':
                calculated_invested_capital += amount
            elif txn.type == 'retrait':
                calculated_invested_capital -= amount
            elif txn.type == 'bonus':
                calculated_invested_capital += amount
            elif txn.type == 'interets':
                calculated_invested_capital += amount
        
        # Use calculated value if transactions exist, otherwise fallback to stored value
        if transactions:
            return calculated_invested_capital
        else:
            return float(obj.invested_capital) if obj.invested_capital else 0
    
    def get_manager(self, obj):
        return obj.managed_by or ''
    
    def get_source(self, obj):
        # Source n'existe pas dans le modèle, retourner vide pour l'instant
        return ''
    
    def to_representation(self, instance):
        try:
            ret = super().to_representation(instance)
        except Exception:
            ret = {
                'id': getattr(instance, 'id', None),
                'fname': getattr(instance, 'fname', '') or '',
                'lname': getattr(instance, 'lname', '') or '',
                'email': getattr(instance, 'email', '') or '',
            }
        # S'assurer que tous les champs sont présents et convertir en camelCase
        ret['firstName'] = instance.fname
        ret['lastName'] = instance.lname
        ret['fullName'] = f"{instance.fname} {instance.lname}".strip()
        ret['createdAt'] = instance.created_at
        try:
            if hasattr(instance, 'completed_transactions'):
                transactions = instance.completed_transactions
            else:
                from .models import Transaction
                transactions = Transaction.objects.filter(
                    client=instance,
                    status__in=COMPLETED_TRANSACTION_STATUSES
                )
            ordered_txns = transactions.order_by('datetime') if hasattr(transactions, 'order_by') else sorted(transactions, key=lambda t: t.datetime)
            calculated_invested_capital = 0
            effective_currency = None
            for txn in ordered_txns:
                amount = float(txn.amount) if txn.amount else 0
                txn_ccy = (getattr(txn, 'amount_currency', None) or 'EUR').strip().upper()
                if txn.type == 'conversion':
                    calculated_invested_capital = amount
                    effective_currency = txn_ccy
                    continue
                if effective_currency is None:
                    effective_currency = txn_ccy
                if txn_ccy != effective_currency:
                    continue
                if txn.type == 'depot':
                    calculated_invested_capital += amount
                elif txn.type == 'retrait':
                    calculated_invested_capital -= amount
                elif txn.type == 'bonus':
                    calculated_invested_capital += amount
                elif txn.type == 'interets':
                    calculated_invested_capital += amount
            if transactions:
                ret['capital'] = calculated_invested_capital
            else:
                ret['capital'] = float(instance.invested_capital) if instance.invested_capital else 0
        except Exception:
            ret['capital'] = float(getattr(instance, 'invested_capital', 0) or 0)
        ret['accountCurrency'] = (getattr(instance, 'account_currency', None) or 'EUR').strip().upper()
        ret['source'] = getattr(instance, 'source', None) or ''
        ret['teamId'] = getattr(instance, 'team_id', None)
        try:
            ret['teamName'] = instance.team.name if instance.team else ''
        except Exception:
            ret['teamName'] = ''
        
        # Get manager user details if managed_by is set
        # managed_by should always contain the user ID
        manager_user = None
        manager_id = None
        if instance.managed_by:
            try:
                # Try to find user by ID first (managed_by should be an ID)
                try:
                    # Check if managed_by is a numeric ID
                    manager_id = int(instance.managed_by)
                    manager_user = DjangoUser.objects.filter(id=manager_id).first()
                except (ValueError, TypeError):
                    # If not numeric, try as username (for backward compatibility)
                    manager_user = DjangoUser.objects.filter(username=instance.managed_by).first()
                    if manager_user:
                        manager_id = manager_user.id
            except Exception:
                pass
        
        if manager_user:
            ret['managerId'] = str(manager_user.id)  # DjangoUser.id
            ret['manager'] = str(manager_user.id)  # Always return the ID, not the username
            ret['managerName'] = f"{manager_user.first_name} {manager_user.last_name}".strip() or manager_user.username
            ret['managerEmail'] = manager_user.email or ''
            # Get manager's team and UserDetails ID for frontend compatibility
            try:
                manager_user_details = manager_user.user_details
                ret['managerUserDetailsId'] = manager_user_details.id  # UserDetails.id for Select component
                manager_team_member = manager_user_details.team_memberships.first()
                if manager_team_member:
                    ret['managerTeamId'] = manager_team_member.team.id
                    ret['managerTeamName'] = manager_team_member.team.name
                else:
                    ret['managerTeamId'] = None
                    ret['managerTeamName'] = ''
            except:
                ret['managerUserDetailsId'] = None
                ret['managerTeamId'] = None
                ret['managerTeamName'] = ''
        else:
            ret['managerId'] = None
            ret['manager'] = instance.managed_by or ''  # Keep original value if user not found
            ret['managerName'] = ''
            ret['managerEmail'] = ''
            ret['managerUserDetailsId'] = None
            ret['managerTeamId'] = None
            ret['managerTeamName'] = ''
        
        # Convertir les champs personnels de snake_case à camelCase
        request = self.context.get('request')
        ret['profilePhoto'] = _get_media_url_for_field(request, instance.profile_photo) or ''
        ret['civility'] = ret.get('civility', '') or ''
        ret['password'] = ret.get('password', '') or ''
        ret['active'] = bool(ret.get('active', True))
        ret['middleName'] = ret.get('middle_name', '') or ''
        ret['legalName'] = ret.get('legal_name', '') or ''
        ret['sex'] = ret.get('sex', '') or ''
        ret['accountVerified'] = bool(ret.get('account_verified', False))
        ret['preferences'] = ret.get('preferences', []) or []
        ret['tradingObjective'] = ret.get('trading_objective', '') or ''
        ret['plannedInvestment12m'] = ret.get('planned_investment_12m', '') or ''
        ret['riskRewardProfile'] = ret.get('risk_reward_profile', '') or ''
        ret['complianceFamilyFlags'] = ret.get('compliance_family_flags', []) or []
        ret['fundsSources'] = ret.get('funds_sources', []) or []
        ret['primaryProfession'] = ret.get('primary_profession', '') or ''
        ret['employerName'] = ret.get('employer_name', '') or ''
        ret['annualNetIncome'] = ret.get('annual_net_income', '') or ''
        ret['totalLiquidities'] = ret.get('total_liquidities', '') or ''
        
        # KYC fields
        ret['identityDocument'] = _get_media_url_for_field(request, instance.identity_document) or ''
        ret['identityDocumentVerso'] = _get_media_url_for_field(request, instance.identity_document_verso) or ''
        ret['proofOfAddress'] = _get_media_url_for_field(request, instance.proof_of_address) or ''
        ret['selfiePhoto'] = _get_media_url_for_field(request, instance.selfie_photo) or ''
        
        ret['kycStatus'] = ret.get('kyc_status', 'pending') or 'pending'
        ret['kycDocumentsReview'] = ret.get('kyc_documents_review', {}) or {}
        ret['kycSubmittedAt'] = ret.get('kyc_submitted_at', None)
        ret['kycReviewedAt'] = ret.get('kyc_reviewed_at', None)
        if instance.birth_date:
            ret['birthDate'] = instance.birth_date.isoformat() if hasattr(instance.birth_date, 'isoformat') else str(instance.birth_date)
        else:
            ret['birthDate'] = None
        ret['birthPlace'] = ret.get('birth_place', '') or ''
        ret['address'] = ret.get('address', '') or ''
        ret['postalCode'] = ret.get('postal_code', '') or ''
        ret['city'] = ret.get('city', '') or ''
        ret['nationality'] = ret.get('nationality', '') or ''
        ret['successor'] = ret.get('successor', '') or ''
        
        # Convertir les champs RIB de snake_case à camelCase
        ret['ribBankName'] = ret.get('rib_bank_name', '') or ''
        ret['ribAccountHolder'] = ret.get('rib_account_holder', '') or ''
        ret['ribBankCode'] = ret.get('rib_bank_code', '') or ''
        ret['ribBranchCode'] = ret.get('rib_branch_code', '') or ''
        ret['ribAccountNumber'] = ret.get('rib_account_number', '') or ''
        ret['ribKey'] = ret.get('rib_key', '') or ''
        ret['ribIban'] = ret.get('rib_iban', '') or ''
        ret['ribBic'] = ret.get('rib_bic', '') or ''
        ret['ribDomiciliation'] = ret.get('rib_domiciliation', '') or ''
        
        # Convertir les champs patrimoniaux de snake_case à camelCase
        ret['professionalActivityStatus'] = ret.get('professional_activity_status', '') or ''
        ret['professionalActivityComment'] = ret.get('professional_activity_comment', '') or ''
        ret['professions'] = ret.get('professions', []) or []
        ret['professionsComment'] = ret.get('professions_comment', '') or ''
        ret['bankName'] = ret.get('bank_name', '') or ''
        ret['currentAccount'] = float(ret.get('current_account', 0) or 0)
        ret['livretAB'] = float(ret.get('livret_ab', 0) or 0)
        ret['pea'] = float(ret.get('pea', 0) or 0)
        ret['pel'] = float(ret.get('pel', 0) or 0)
        ret['ldd'] = float(ret.get('ldd', 0) or 0)
        ret['cel'] = float(ret.get('cel', 0) or 0)
        ret['csl'] = float(ret.get('csl', 0) or 0)
        ret['securitiesAccount'] = float(ret.get('securities_account', 0) or 0)
        ret['lifeInsurance'] = float(ret.get('life_insurance', 0) or 0)
        ret['savingsComment'] = ret.get('savings_comment', '') or ''
        ret['totalWealth'] = float(ret.get('total_wealth', 0) or 0)
        ret['objectives'] = ret.get('objectives', []) or []
        ret['objectivesComment'] = ret.get('objectives_comment', '') or ''
        ret['experience'] = ret.get('experience', []) or []
        ret['experienceComment'] = ret.get('experience_comment', '') or ''
        ret['taxOptimization'] = bool(ret.get('tax_optimization', False))
        ret['taxOptimizationComment'] = ret.get('tax_optimization_comment', '') or ''
        ret['annualHouseholdIncome'] = float(ret.get('annual_household_income', 0) or 0)
        
        # Convertir les champs wallet de snake_case à camelCase
        ret['investedCapital'] = float(ret.get('invested_capital', 0) or 0)
        ret['tradingPortfolio'] = float(ret.get('trading_portfolio', 0) or 0)
        ret['bonus'] = float(ret.get('bonus', 0) or 0)
        # availableFunds is calculated on frontend
        
        # Méthodes de paiement
        ret['paymentMethods'] = ret.get('payment_methods', []) or []
        
        # Fonctionnalités diverses
        ret['tradingEnabled'] = bool(ret.get('trading_enabled', False))
        ret['showPositionPrices'] = bool(ret.get('show_position_prices', False))
        ret['showTermGains'] = bool(ret.get('show_term_gains', False))
        ret['bannerMessage'] = ret.get('banner_message', '') or ''
        ret['referralEnabled'] = bool(ret.get('referral_enabled', True))
        ret['referralOfferText'] = ret.get('referral_offer_text', '') or ''
        ret['contractPreviewEnabled'] = bool(ret.get('contract_preview_enabled', True))
        ret['importedContractPreviewEnabled'] = bool(ret.get('imported_contract_preview_enabled', False))

        pending_count = getattr(instance, 'pending_positions_count', None)
        if pending_count is None:
            try:
                from .models import Position
                pending_count = Position.objects.filter(client=instance, status='pending').count()
            except Exception:
                pending_count = 0
        ret['pendingPositionsCount'] = int(pending_count or 0)

        return ret


class ClientSuccessorSerializer(serializers.ModelSerializer):
    firstName = serializers.CharField(source='first_name', required=False, allow_blank=True)
    lastName = serializers.CharField(source='last_name', required=False, allow_blank=True)
    postalCode = serializers.CharField(source='postal_code', required=False, allow_blank=True)
    sharePercentage = serializers.IntegerField(source='share_percentage', required=False, allow_null=True)
    identityDocument = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)

    class Meta:
        model = ClientSuccessor
        fields = [
            'id', 'firstName', 'lastName', 'email', 'phone',
            'address', 'postalCode', 'city', 'country',
            'sharePercentage', 'identityDocument', 'order',
            'createdAt', 'updatedAt',
        ]
        read_only_fields = ['id', 'createdAt', 'updatedAt']

    def get_identityDocument(self, obj):
        request = self.context.get('request')
        return _get_media_url_for_field(request, obj.identity_document)


class ClientChatMessageSerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    conversationId = serializers.SerializerMethodField()
    attachmentUrl = serializers.SerializerMethodField()
    attachmentName = serializers.SerializerMethodField()

    class Meta:
        model = ClientChatMessage
        fields = [
            'id',
            'client',
            'conversationId',
            'manager_user',
            'sender',
            'message',
            'attachmentUrl',
            'attachmentName',
            'read_by_client',
            'read_by_manager',
            'createdAt',
        ]

    def get_conversationId(self, obj):
        return getattr(obj.conversation, 'id', None)

    def get_attachmentUrl(self, obj):
        return _get_media_url_for_field(self.context.get('request'), obj.attachment)

    def get_attachmentName(self, obj):
        if not getattr(obj, 'attachment', None):
            return ''
        try:
            return (obj.attachment.name or '').split('/')[-1]
        except Exception:
            return ''


class ClientConversationSerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    lastMessageAt = serializers.SerializerMethodField()
    lastMessagePreview = serializers.SerializerMethodField()

    class Meta:
        model = ClientConversation
        fields = [
            'id',
            'client',
            'manager_user',
            'subject',
            'closed',
            'createdAt',
            'updatedAt',
            'lastMessageAt',
            'lastMessagePreview',
        ]

    def _get_last_message(self, obj):
        # Fallback to None when there are no messages.
        try:
            return obj.messages.order_by('-created_at').first()
        except Exception:
            return None

    def get_lastMessageAt(self, obj):
        m = self._get_last_message(obj)
        return m.created_at if m else None

    def get_lastMessagePreview(self, obj):
        m = self._get_last_message(obj)
        if not m:
            return ''
        text = (m.message or '').strip()
        if not text and getattr(m, 'attachment', None):
            return 'Pièce jointe'
        return (text[:120] + '…') if len(text) > 120 else text

class TeamSerializer(serializers.ModelSerializer):
    class Meta:
        model = Team
        fields = ['id', 'name', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

class UserDetailsSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    firstName = serializers.SerializerMethodField()
    lastName = serializers.SerializerMethodField()
    username = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    teamId = serializers.SerializerMethodField()
    teamName = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    mobile = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    profilePhoto = serializers.SerializerMethodField()
    status = serializers.CharField(required=False, allow_blank=True)
    availabilitySchedule = serializers.JSONField(source='availability_schedule', required=False, allow_null=True)

    class Meta:
        model = UserDetails
        fields = [
            'id', 'firstName', 'lastName', 'username', 'email',
            'role', 'phone', 'mobile', 'teamId', 'teamName', 'active', 'createdAt', 'profilePhoto',
            'status', 'availabilitySchedule'
        ]
        read_only_fields = ['id']

    def _django_user(self, obj):
        try:
            return obj.django_user
        except Exception:
            return None

    def get_firstName(self, obj):
        user = self._django_user(obj)
        return user.first_name if user else ''

    def get_lastName(self, obj):
        user = self._django_user(obj)
        return user.last_name if user else ''

    def get_username(self, obj):
        user = self._django_user(obj)
        return user.username if user else ''

    def get_email(self, obj):
        user = self._django_user(obj)
        return user.email if user else ''

    def get_phone(self, obj):
        return obj.phone if obj.phone else ''

    def get_mobile(self, obj):
        # mobile field does not exist on UserDetails; return empty string
        return ''

    def get_teamId(self, obj):
        team_member = obj.team_memberships.first()
        return team_member.team_id if team_member else None

    def get_teamName(self, obj):
        team_member = obj.team_memberships.first()
        if not team_member or not team_member.team_id:
            return None
        try:
            return team_member.team.name
        except Exception:
            return None

    def get_profilePhoto(self, obj):
        request = self.context.get('request')
        return _get_media_url_for_field(request, getattr(obj, 'profile_photo', None)) or ''
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['isLeader'] = instance.role == 'teamleader'
        team_member = instance.team_memberships.first()
        ret['teamId'] = team_member.team_id if team_member else None
        if team_member and team_member.team_id:
            try:
                ret['teamName'] = team_member.team.name
            except Exception:
                ret['teamName'] = None
        else:
            ret['teamName'] = None
        ret['status'] = instance.status if instance.status else 'offline'
        ret['availabilitySchedule'] = instance.availability_schedule if instance.availability_schedule else {}
        return ret

class TeamMemberSerializer(serializers.ModelSerializer):
    userId = serializers.CharField(source='user.id', read_only=True)
    userData = serializers.SerializerMethodField()
    isLeader = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)

    class Meta:
        model = TeamMember
        fields = ['userId', 'userData', 'isLeader', 'createdAt']

    def get_userData(self, obj):
        user_details = obj.user
        django_user = user_details.django_user
        return {
            'firstName': django_user.first_name if django_user else '',
            'lastName': django_user.last_name if django_user else '',
            'role': user_details.role,
        }
    
    def get_isLeader(self, obj):
        return obj.user.role == 'teamleader'

class TeamDetailSerializer(serializers.Serializer):
    team = TeamSerializer()
    members = TeamMemberSerializer(many=True, source='team_members')

class LogSerializer(serializers.ModelSerializer):
    userId = serializers.SerializerMethodField()
    userName = serializers.SerializerMethodField()
    eventType = serializers.CharField(source='event_type', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    oldValue = serializers.JSONField(source='old_value', read_only=True)
    newValue = serializers.JSONField(source='new_value', read_only=True)
    
    class Meta:
        model = Log
        fields = ['id', 'eventType', 'userId', 'userName', 'createdAt', 'details', 'oldValue', 'newValue']
        read_only_fields = ['id', 'createdAt']
    
    def get_userId(self, obj):
        return obj.user_id.id if obj.user_id else None
    
    def get_userName(self, obj):
        if obj.user_id:
            return f"{obj.user_id.first_name} {obj.user_id.last_name}".strip() or obj.user_id.username
        # If no user_id but we have client_name in details (client-created transaction)
        if obj.details and obj.details.get('client_name'):
            return obj.details.get('client_name')
        return None
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['eventType'] = instance.event_type
        ret['userId'] = instance.user_id.id if instance.user_id else None
        # Get user name from user_id if available, otherwise from client_name in details
        if instance.user_id:
            ret['userName'] = f"{instance.user_id.first_name} {instance.user_id.last_name}".strip() or instance.user_id.username
        elif instance.details and instance.details.get('client_name'):
            ret['userName'] = instance.details.get('client_name')
        else:
            ret['userName'] = None
        ret['createdAt'] = instance.created_at
        ret['details'] = instance.details if instance.details else {}
        ret['oldValue'] = instance.old_value if instance.old_value else {}
        ret['newValue'] = instance.new_value if instance.new_value else {}
        return ret


class PositionDeletionRecordSerializer(serializers.ModelSerializer):
    positionId = serializers.CharField(source='position_id', read_only=True)
    clientId = serializers.CharField(source='client_id', read_only=True)
    transactionId = serializers.CharField(source='transaction_id', read_only=True, allow_null=True)
    productId = serializers.CharField(source='product_id', read_only=True, allow_null=True)
    actorUserId = serializers.SerializerMethodField()
    actorUserName = serializers.SerializerMethodField()
    batchId = serializers.CharField(source='batch_id', read_only=True, allow_null=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)

    class Meta:
        model = PositionDeletionRecord
        fields = [
            'id', 'positionId', 'clientId', 'transactionId', 'productId', 'snapshot', 'trigger',
            'actorUserId', 'actorUserName', 'batchId', 'details', 'createdAt',
        ]
        read_only_fields = fields

    def get_actorUserId(self, obj):
        return obj.actor_user_id if obj.actor_user_id else None

    def get_actorUserName(self, obj):
        u = obj.actor_user
        if not u:
            return None
        return f"{u.first_name} {u.last_name}".strip() or u.username


class ClientHistoryLogSerializer(serializers.ModelSerializer):
    """Serializer for client history logs (actions performed ON the client)"""
    userId = serializers.SerializerMethodField()
    userName = serializers.SerializerMethodField()
    eventType = serializers.CharField(source='event_type', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    oldValue = serializers.JSONField(source='old_value', read_only=True)
    newValue = serializers.JSONField(source='new_value', read_only=True)
    
    class Meta:
        model = Log
        fields = ['id', 'eventType', 'userId', 'userName', 'createdAt', 'details', 'oldValue', 'newValue']
        read_only_fields = ['id', 'createdAt']
    
    def get_userId(self, obj):
        return obj.user_id.id if obj.user_id else None
    
    def get_userName(self, obj):
        if obj.user_id:
            return f"{obj.user_id.first_name} {obj.user_id.last_name}".strip() or obj.user_id.username
        # If no user_id but we have client_name in details (client-created transaction)
        if obj.details and obj.details.get('client_name'):
            return obj.details.get('client_name')
        return None
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['eventType'] = instance.event_type
        ret['userId'] = instance.user_id.id if instance.user_id else None
        if instance.user_id:
            ret['userName'] = f"{instance.user_id.first_name} {instance.user_id.last_name}".strip() or instance.user_id.username
        elif instance.details and instance.details.get('client_name'):
            ret['userName'] = instance.details.get('client_name')
        else:
            ret['userName'] = None
        ret['createdAt'] = instance.created_at
        ret['details'] = instance.details if instance.details else {}
        ret['oldValue'] = instance.old_value if instance.old_value else {}
        ret['newValue'] = instance.new_value if instance.new_value else {}
        return ret

class ClientPlatformLogSerializer(serializers.ModelSerializer):
    """Serializer for client platform logs (actions performed BY the client)"""
    actionType = serializers.CharField(source='action_type', read_only=True)
    origin = serializers.CharField(read_only=True)
    actionDetails = serializers.JSONField(source='action_details', read_only=True)
    ipAddress = serializers.CharField(source='ip_address', read_only=True, allow_null=True)
    userAgent = serializers.CharField(source='user_agent', read_only=True, allow_null=True)
    device = serializers.CharField(read_only=True, allow_null=True)
    os = serializers.CharField(read_only=True, allow_null=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    clientId = serializers.CharField(source='client.id', read_only=True)
    
    class Meta:
        model = ClientPlatformLog
        fields = ['id', 'actionType', 'origin', 'actionDetails', 'ipAddress', 'userAgent', 'device', 'os', 'createdAt', 'clientId']
        read_only_fields = ['id', 'createdAt']
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['actionType'] = instance.action_type
        ret['origin'] = instance.origin
        ret['actionDetails'] = instance.action_details if instance.action_details else {}
        ret['ipAddress'] = instance.ip_address
        ret['userAgent'] = instance.user_agent
        ret['device'] = instance.device
        ret['os'] = instance.os
        ret['createdAt'] = instance.created_at
        ret['clientId'] = instance.client.id
        return ret


class PlatformLogWithClientSerializer(ClientPlatformLogSerializer):
    """ClientPlatformLog serializer with clientDisplayName for aggregated platform logs view."""
    clientDisplayName = serializers.SerializerMethodField()

    class Meta(ClientPlatformLogSerializer.Meta):
        fields = ClientPlatformLogSerializer.Meta.fields + ['clientDisplayName']

    def get_clientDisplayName(self, obj):
        if not obj.client:
            return ''
        fname = (obj.client.fname or '').strip()
        lname = (obj.client.lname or '').strip()
        return f'{fname} {lname}'.strip() or obj.client.email or obj.client.id


class AssetSerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    alphaVantageSymbol = serializers.CharField(source='alpha_vantage_symbol', required=False, allow_blank=True)
    tradingViewSymbol = serializers.CharField(source='trading_view_symbol', required=False, allow_blank=True)
    sourceIndex = serializers.CharField(source='source_index', required=False, allow_blank=True)
    logoUrl = serializers.SerializerMethodField()
    lastPrice = serializers.DecimalField(source='last_price', max_digits=15, decimal_places=4, read_only=True, allow_null=True)
    lastPriceUpdate = serializers.DateTimeField(source='last_price_update', read_only=True, allow_null=True)
    priceChange = serializers.DecimalField(source='price_change', max_digits=15, decimal_places=4, read_only=True, allow_null=True)
    priceChangePercent = serializers.DecimalField(source='price_change_percent', max_digits=10, decimal_places=4, read_only=True, allow_null=True)
    marketCap = serializers.IntegerField(source='market_cap', read_only=True, allow_null=True)
    marketCapCurrency = serializers.CharField(source='market_cap_currency', required=False, allow_blank=True)
    foundedYear = serializers.IntegerField(source='founded_year', read_only=True, allow_null=True)
    
    class Meta:
        model = Asset
        fields = [
            'id', 'type', 'name', 'reference', 'category', 'subcategory', 'default',
            'alphaVantageSymbol', 'tradingViewSymbol', 'exchange', 'currency', 'region', 'sourceIndex', 'logoUrl',
            'lastPrice', 'lastPriceUpdate', 'priceChange', 'priceChangePercent',
            'description', 'sector', 'industry', 'headquarters', 'ceo', 'employees', 'website',
            'marketCap', 'marketCapCurrency', 'foundedYear', 'country',
            'createdAt', 'updatedAt'
        ]
        read_only_fields = ['id', 'createdAt', 'updatedAt', 'lastPrice', 'lastPriceUpdate', 'priceChange', 'priceChangePercent']
    
    def get_logoUrl(self, obj):
        """Proxy logo URLs so external assets (Clearbit, CoinGecko, etc.) and our MinIO load reliably on platform."""
        request = self.context.get('request')
        try:
            return _get_proxy_url_for_logo(request, getattr(obj, 'logo_url', None))
        except Exception:
            return None
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['default'] = bool(getattr(instance, 'default', False))
        ret['createdAt'] = getattr(instance, 'created_at', None)
        ret['updatedAt'] = getattr(instance, 'updated_at', None)
        last_price = getattr(instance, 'last_price', None)
        if last_price:
            ret['lastPrice'] = float(last_price)
        price_change = getattr(instance, 'price_change', None)
        if price_change:
            ret['priceChange'] = float(price_change)
        price_change_percent = getattr(instance, 'price_change_percent', None)
        if price_change_percent:
            ret['priceChangePercent'] = float(price_change_percent)
        market_cap = getattr(instance, 'market_cap', None)
        if market_cap is not None:
            try:
                ret['marketCap'] = int(market_cap)
            except Exception:
                pass
        return ret

class ClientAssetSerializer(serializers.ModelSerializer):
    asset = AssetSerializer(read_only=True)
    assetId = serializers.CharField(write_only=True, required=False)
    clientId = serializers.CharField(source='client.id', read_only=True)
    featured = serializers.BooleanField()
    availabilityStart = serializers.DateField(source='availability_start', required=False, allow_null=True)
    availabilityEnd = serializers.DateField(source='availability_end', required=False, allow_null=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ClientAsset
        fields = ['id', 'clientId', 'asset', 'assetId', 'featured', 'availabilityStart', 'availabilityEnd', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['clientId'] = instance.client.id
        # Only serialize asset if it exists (handle case where asset was deleted but ClientAsset remains)
        if instance.asset:
            ret['asset'] = AssetSerializer(instance.asset, context=self.context).data
            ret['assetId'] = instance.asset.id
        else:
            ret['asset'] = None
            ret['assetId'] = None
        ret['featured'] = bool(instance.featured)
        ret['availabilityStart'] = instance.availability_start
        ret['availabilityEnd'] = instance.availability_end
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        return ret

class RIBSerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    iban = serializers.CharField(required=True, allow_blank=False)
    bic = serializers.CharField(required=True, allow_blank=False)
    bankName = serializers.CharField(source='bank_name', required=False, allow_blank=True)
    accountHolder = serializers.CharField(source='account_holder', required=True, allow_blank=False)
    bankCode = serializers.CharField(source='bank_code', required=False, allow_blank=True)
    branchCode = serializers.CharField(source='branch_code', required=False, allow_blank=True)
    accountNumber = serializers.CharField(source='account_number', required=False, allow_blank=True)
    ribKey = serializers.CharField(source='rib_key', required=False, allow_blank=True)
    motif = serializers.CharField(required=False, allow_blank=True, max_length=512)
    
    class Meta:
        model = RIB
        fields = ['id', 'name', 'iban', 'bic', 'bankName', 'accountHolder', 'bankCode', 'branchCode', 'accountNumber', 'ribKey', 'domiciliation', 'motif', 'default', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['bankName'] = getattr(instance, 'bank_name', '') or ''
        ret['accountHolder'] = getattr(instance, 'account_holder', '') or ''
        ret['bankCode'] = getattr(instance, 'bank_code', '') or ''
        ret['branchCode'] = getattr(instance, 'branch_code', '') or ''
        ret['accountNumber'] = getattr(instance, 'account_number', '') or ''
        ret['ribKey'] = getattr(instance, 'rib_key', '') or ''
        ret['motif'] = getattr(instance, 'motif', '') or ''
        ret['default'] = bool(getattr(instance, 'default', False))
        ret['createdAt'] = getattr(instance, 'created_at', None)
        ret['updatedAt'] = getattr(instance, 'updated_at', None)
        return ret

class ReferralProspectCreateSerializer(serializers.Serializer):
    code = serializers.CharField(required=True, allow_blank=False)
    fname = serializers.CharField(required=True, allow_blank=False, max_length=50)
    lname = serializers.CharField(required=True, allow_blank=False, max_length=50)
    email = serializers.EmailField(required=True)
    phone = serializers.CharField(required=False, allow_blank=True, max_length=20)

class ClientRIBSerializer(serializers.ModelSerializer):
    rib = RIBSerializer(read_only=True)
    ribId = serializers.CharField(write_only=True, required=False)
    clientId = serializers.CharField(source='client.id', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ClientRIB
        fields = ['id', 'clientId', 'rib', 'ribId', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['clientId'] = instance.client.id
        try:
            ret['rib'] = RIBSerializer(instance.rib).data if instance.rib_id else None
        except Exception:
            ret['rib'] = None
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        return ret


class WalletSerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    name = serializers.CharField(required=True, allow_blank=False)
    assetSymbol = serializers.CharField(source='asset_symbol', required=True, allow_blank=False)
    walletAddress = serializers.CharField(source='wallet_address', required=True, allow_blank=False)
    memoOrTag = serializers.CharField(source='memo_or_tag', required=False, allow_blank=True)
    network = serializers.CharField(required=True, allow_blank=False)

    class Meta:
        model = Wallet
        fields = ['id', 'name', 'assetSymbol', 'network', 'walletAddress', 'memoOrTag', 'default', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['assetSymbol'] = getattr(instance, 'asset_symbol', '') or ''
        ret['walletAddress'] = getattr(instance, 'wallet_address', '') or ''
        ret['memoOrTag'] = getattr(instance, 'memo_or_tag', '') or ''
        ret['default'] = bool(getattr(instance, 'default', False))
        ret['createdAt'] = getattr(instance, 'created_at', None)
        ret['updatedAt'] = getattr(instance, 'updated_at', None)
        return ret


class ClientWalletSerializer(serializers.ModelSerializer):
    wallet = WalletSerializer(read_only=True)
    walletId = serializers.CharField(write_only=True, required=False)
    clientId = serializers.CharField(source='client.id', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)

    class Meta:
        model = ClientWallet
        fields = ['id', 'clientId', 'wallet', 'walletId', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['clientId'] = instance.client.id
        try:
            ret['wallet'] = WalletSerializer(instance.wallet).data if instance.wallet_id else None
        except Exception:
            ret['wallet'] = None
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        return ret

class UsefulLinkSerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    image = serializers.SerializerMethodField()
    imageUrl = serializers.SerializerMethodField()
    url = serializers.CharField(required=True, allow_blank=False)
    
    class Meta:
        model = UsefulLink
        fields = ['id', 'name', 'url', 'description', 'image', 'imageUrl', 'button', 'default', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt', 'imageUrl', 'image']
    
    def get_image(self, obj):
        return self.get_imageUrl(obj)
    
    def get_imageUrl(self, obj):
        request = self.context.get('request')
        try:
            return _get_media_url_for_field(request, getattr(obj, 'image', None))
        except Exception:
            return None
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['default'] = bool(getattr(instance, 'default', False))
        ret['createdAt'] = getattr(instance, 'created_at', None)
        ret['updatedAt'] = getattr(instance, 'updated_at', None)
        return ret

class ClientUsefulLinkSerializer(serializers.ModelSerializer):
    usefulLink = UsefulLinkSerializer(source='useful_link', read_only=True)
    usefulLinkId = serializers.CharField(write_only=True, required=False)
    clientId = serializers.CharField(source='client.id', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ClientUsefulLink
        fields = ['id', 'clientId', 'usefulLink', 'usefulLinkId', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['clientId'] = instance.client.id
        request = self.context.get('request')
        try:
            ret['usefulLink'] = UsefulLinkSerializer(
                instance.useful_link, context={'request': request}
            ).data if instance.useful_link_id else None
        except Exception:
            ret['usefulLink'] = None
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        return ret

class TransactionSerializer(serializers.ModelSerializer):
    clientId = serializers.CharField(source='client.id', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    productId = serializers.CharField(source='product.id', read_only=True, allow_null=True)
    assetId = serializers.CharField(source='asset.id', read_only=True, allow_null=True)
    assetType = serializers.CharField(source='asset.type', read_only=True, allow_null=True)
    from_field = serializers.CharField(source='transfer_from', allow_null=True, required=False)
    to_field = serializers.CharField(source='transfer_to', allow_null=True, required=False)
    positionsCount = serializers.SerializerMethodField()

    def get_positionsCount(self, obj):
        cnt = getattr(obj, 'positions_count', None)
        if cnt is not None:
            return cnt
        # Avoid extra COUNT when positions were prefetch_related (no annotate on queryset)
        cache = getattr(obj, '_prefetched_objects_cache', None)
        if cache is not None and 'positions' in cache:
            return len(cache['positions'])
        return obj.positions.count()

    class Meta:
        model = Transaction
        fields = [
            'id', 'clientId', 'type', 'amount', 'amount_currency', 'description', 'status', 'datetime',
            'createdAt', 'updatedAt', 'productId', 'assetId', 'assetType', 'from_field', 'to_field',
            'fx_rate_eur_to_asset', 'amount_in_asset_currency',
            'subscription_details', 'subscription_first_name', 'subscription_last_name',
            'subscription_birth_date', 'subscription_city', 'subscription_ip',
            'subscription_date', 'subscription_duration', 'subscription_interest_period',
            'subscription_profitability', 'subscription_investment', 'subscription_profits',
            'subscription_total', 'subscription_contract_end', 'subscription_signature',
            'position_generation_history', 'positionsCount',
        ]
        read_only_fields = ['id', 'createdAt', 'updatedAt', 'positionsCount']

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['clientId'] = instance.client.id
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        # Ensure datetime is in ISO 8601 format in local timezone (not UTC)
        if instance.datetime:
            # Convert to local timezone before formatting
            from django.utils import timezone as dj_timezone
            local_dt = instance.datetime
            # If datetime is timezone-aware and not in local timezone, convert it
            if dj_timezone.is_aware(local_dt):
                local_tz = dj_timezone.get_current_timezone()
                local_dt = local_dt.astimezone(local_tz)
            # Format without timezone info to avoid confusion
            ret['datetime'] = local_dt.strftime('%Y-%m-%dT%H:%M:%S')
        ret['from'] = instance.transfer_from
        ret['to'] = instance.transfer_to
        ret['amountCurrency'] = (getattr(instance, 'amount_currency', None) or 'EUR').strip().upper()
        product_for_display = None
        endpoint_product_id = _transfer_endpoint_product_id(instance)
        if endpoint_product_id:
            try:
                product_for_display = (
                    Product.objects.filter(id=endpoint_product_id)
                    .only('id', 'name', 'reference', 'type')
                    .first()
                )
            except Exception:
                product_for_display = None
        if not product_for_display and instance.product:
            product_for_display = instance.product
        if product_for_display:
            ret['productId'] = product_for_display.id
            ret['productName'] = product_for_display.name
            ret['productReference'] = product_for_display.reference
            ret['productType'] = getattr(product_for_display, 'type', None) or ''
        if getattr(instance, 'asset', None):
            ret['assetId'] = instance.asset.id
            ret['assetName'] = instance.asset.name
            ret['assetReference'] = instance.asset.reference
            ret['assetType'] = instance.asset.type
        return ret


class PositionSerializer(serializers.ModelSerializer):
    clientId = serializers.CharField(source='client.id', read_only=True)
    clientName = serializers.SerializerMethodField()
    productId = serializers.SerializerMethodField()
    productName = serializers.SerializerMethodField()
    productType = serializers.SerializerMethodField()
    productReference = serializers.SerializerMethodField()
    transactionId = serializers.CharField(source='transaction.id', read_only=True, allow_null=True)
    assetId = serializers.CharField(source='asset.id', read_only=True, allow_null=True)
    assetName = serializers.CharField(source='asset.name', read_only=True, allow_null=True)
    assetType = serializers.CharField(source='asset.type', read_only=True, allow_null=True)
    assetReference = serializers.CharField(source='asset.reference', read_only=True, allow_null=True)
    assetCurrency = serializers.SerializerMethodField()
    amountCurrency = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)

    class Meta:
        model = Position
        fields = [
            'id',
            'clientId', 'clientName',
            'productId', 'productName', 'productType', 'productReference',
            'transactionId',
            'assetId', 'assetName', 'assetType', 'assetReference', 'assetCurrency', 'amountCurrency',
            'period_index', 'period_date',
            'invested_amount',
            'entry_price', 'quantity',
            'fx_rate_eur_to_asset', 'invested_amount_asset_currency',
            'expected_profit', 'expected_total',
            'opened_at', 'closed_at', 'profit_loss',
            'status',
            'createdAt', 'updatedAt',
        ]

    def get_clientName(self, obj):
        try:
            return f"{obj.client.fname} {obj.client.lname}".strip()
        except Exception:
            return ''

    def get_productId(self, obj):
        try:
            return obj.product.id if obj.product else None
        except Exception:
            return None

    def get_productName(self, obj):
        try:
            return obj.product.name if obj.product else None
        except Exception:
            return None

    def get_productType(self, obj):
        try:
            return obj.product.type if obj.product else None
        except Exception:
            return None

    def get_productReference(self, obj):
        try:
            return obj.product.reference if obj.product else None
        except Exception:
            return None

    def get_assetCurrency(self, obj):
        try:
            return obj.asset.currency if obj.asset else None
        except Exception:
            return None

    def get_amountCurrency(self, obj):
        try:
            return (obj.transaction.amount_currency or 'EUR').strip().upper() if obj.transaction else 'EUR'
        except Exception:
            return 'EUR'


class ProductCategorySerializer(serializers.ModelSerializer):
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ProductCategory
        fields = ['id', 'title', 'url', 'subcategories', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt']
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        return ret

class ProductSerializer(serializers.ModelSerializer):
    categoryId = serializers.CharField(source='category.id', read_only=True, allow_null=True)
    categoryTitle = serializers.CharField(source='category.title', read_only=True, allow_null=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    imageUrl = serializers.SerializerMethodField()
    technicalSheetUrl = serializers.SerializerMethodField()
    assetAllocations = serializers.SerializerMethodField()
    
    class Meta:
        model = Product
        fields = [
            'id', 'name', 'reference', 'type', 'categoryId', 'categoryTitle', 'subcategory', 'status', 
            'profitability', 'duration', 'description', 'cgv', 'image', 'imageUrl',
            'technical_sheet', 'technicalSheetUrl',
            'no_profitability', 'is_variable_profitability', 'variable_profitability', 'profitability_period',
            'interest_period',
            'availability_start', 'availability_end',
            'link_to_assets', 'min_entry_value', 'max_entry_value',
            'default', 'available_funds',
            'assetAllocations',
            'createdAt', 'updatedAt'
        ]
        read_only_fields = ['id', 'createdAt', 'updatedAt', 'imageUrl', 'technicalSheetUrl']
        extra_kwargs = {
            'image': {'use_url': False, 'required': False, 'allow_null': True},
            'technical_sheet': {'use_url': False, 'required': False, 'allow_null': True},
        }
    
    def get_imageUrl(self, obj):
        request = self.context.get('request')
        try:
            image_url = _get_media_url_for_field(request, getattr(obj, 'image', None))
        except Exception:
            image_url = None
        if image_url:
            return image_url

        # Shared-bucket fallback: another deployment may have uploaded the image
        # with the same product ID while this DB row still has image=NULL.
        storage_path = _find_shared_product_image_storage_path(obj)
        if not storage_path:
            return None
        try:
            storage = obj._meta.get_field('image').storage
        except Exception:
            return None
        return _get_media_url_for_storage_path(request, storage, storage_path)

    def get_technicalSheetUrl(self, obj):
        request = self.context.get('request')
        try:
            return _get_media_url_for_field(request, getattr(obj, 'technical_sheet', None))
        except Exception:
            return None

    def get_assetAllocations(self, obj):
        request = self.context.get('request')
        try:
            allocations = ProductAssetAllocation.objects.filter(product=obj).select_related('asset').order_by('created_at')
        except Exception:
            return []
        items = []
        for alloc in allocations:
            try:
                asset = alloc.asset
                items.append({
                    'id': alloc.id,
                    'assetId': asset.id,
                    'assetName': asset.name,
                    'assetType': asset.type,
                    'proportion': float(alloc.proportion) if alloc.proportion is not None else 0,
                    'asset': {
                        'id': asset.id,
                        'name': asset.name,
                        'reference': asset.reference or '',
                        'type': asset.type,
                        'logoUrl': _get_proxy_url_for_logo(request, asset.logo_url) or '',
                    }
                })
            except Exception:
                continue
        return items
    
    def to_internal_value(self, data):
        # Convert camelCase to snake_case for backend compatibility
        camel_to_snake = {
            'categoryId': 'category_id',
            'noProfitability': 'no_profitability',
            'isVariableProfitability': 'is_variable_profitability',
            'variableProfitability': 'variable_profitability',
            'profitabilityPeriod': 'profitability_period',
            'interestPeriod': 'interest_period',
            'availabilityStart': 'availability_start',
            'availabilityEnd': 'availability_end',
            'linkToAssets': 'link_to_assets',
            'minEntryValue': 'min_entry_value',
            'maxEntryValue': 'max_entry_value',
            'availableFunds': 'available_funds',
        }
        
        # Create a copy to avoid modifying the original
        internal_data = {}
        for key, value in data.items():
            if key in camel_to_snake:
                internal_data[camel_to_snake[key]] = value
            else:
                internal_data[key] = value

        # Normalize booleans that historically arrived as 'Oui'/'Non'
        if 'available_funds' in internal_data:
            v = internal_data.get('available_funds')
            if isinstance(v, str):
                internal_data['available_funds'] = v.strip().lower() in ['oui', 'true', '1', 'yes']
            else:
                internal_data['available_funds'] = bool(v)
        
        return super().to_internal_value(internal_data)
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        try:
            category = instance.category
        except Exception:
            category = None
        ret['categoryId'] = category.id if category else None
        ret['categoryTitle'] = category.title if category else None
        ret['createdAt'] = getattr(instance, 'created_at', None)
        ret['updatedAt'] = getattr(instance, 'updated_at', None)
        # Convert snake_case to camelCase for frontend compatibility
        # no_profitability is now a boolean (True = no profitability, False = has profitability)
        ret['noProfitability'] = ret.pop('no_profitability', True)
        ret['isVariableProfitability'] = ret.pop('is_variable_profitability', 'Non')
        ret['variableProfitability'] = ret.pop('variable_profitability', '')
        ret['profitabilityPeriod'] = ret.pop('profitability_period', '')
        ret['interestPeriod'] = ret.pop('interest_period', '')
        ret['availabilityStart'] = ret.pop('availability_start', None)
        ret['availabilityEnd'] = ret.pop('availability_end', None)
        ret['linkToAssets'] = ret.pop('link_to_assets', 'Non')
        ret['minEntryValue'] = ret.pop('min_entry_value', None)
        ret['maxEntryValue'] = ret.pop('max_entry_value', None)
        ret['default'] = bool(ret.pop('default', False))
        ret['availableFunds'] = bool(ret.pop('available_funds', False))
        # Type is now a real field in the model, so it's already in ret
        # Handle image URL - get_imageUrl already handles proxy URL conversion
        # Just ensure None values are handled correctly
        if not getattr(instance, 'image', None):
            ret['imageUrl'] = None
        elif ret.get('imageUrl') == '':
            ret['imageUrl'] = None
        ret['image'] = ret.get('imageUrl')
        # Fiche technique (PDF)
        ret['technicalSheetUrl'] = ret.get('technicalSheetUrl') or None
        if not getattr(instance, 'technical_sheet', None):
            ret['technicalSheetUrl'] = None
        elif ret.get('technicalSheetUrl') == '':
            ret['technicalSheetUrl'] = None
        # Ne pas exposer le chemin brut du fichier
        ret.pop('technical_sheet', None)
        if self.context.get('resolve_text_variables'):
            ret = apply_to_product_dict(ret)
        return ret

class ClientProductSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)
    productId = serializers.CharField(write_only=True, required=False)
    clientId = serializers.CharField(source='client.id', read_only=True)
    featured = serializers.BooleanField()
    showRates = serializers.BooleanField(source='show_rates', required=False)
    availabilityStart = serializers.DateField(source='availability_start', required=False, allow_null=True)
    availabilityEnd = serializers.DateField(source='availability_end', required=False, allow_null=True)
    overrides = serializers.JSONField(required=False, allow_null=True)
    isCustomized = serializers.SerializerMethodField()
    baseProduct = serializers.SerializerMethodField()
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ClientProduct
        fields = [
            'id', 'clientId', 'product', 'productId', 'featured', 'showRates', 'availabilityStart', 'availabilityEnd',
            'overrides', 'isCustomized', 'baseProduct', 'createdAt', 'updatedAt',
        ]
        read_only_fields = ['id', 'product', 'isCustomized', 'baseProduct', 'createdAt', 'updatedAt']
        extra_kwargs = {
            'overrides': {'required': False, 'allow_null': True},
        }

    def get_isCustomized(self, obj):
        return bool(obj.overrides)

    def get_baseProduct(self, obj):
        if not obj.product or not (obj.overrides or {}):
            return None
        base_context = {**self.context, 'resolve_text_variables': False}
        return ProductSerializer(obj.product, context=base_context).data

    def validate_overrides(self, value):
        clean, err = normalize_overrides_incoming(value)
        if err:
            raise serializers.ValidationError(err)
        return {} if clean is None else clean

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['clientId'] = instance.client.id
        request = self.context.get('request')
        if instance.product:
            base_context = {**self.context, 'request': request, 'resolve_text_variables': False}
            base_data = ProductSerializer(instance.product, context=base_context).data
            ovr = instance.overrides or {}
            if ovr:
                merged = merge_serialized_product_with_overrides(base_data, ovr)
                if self.context.get('resolve_text_variables', True):
                    merged = apply_to_product_dict(merged)
                ret['product'] = merged
                ret['baseProduct'] = base_data
            else:
                product_data = base_data
                if self.context.get('resolve_text_variables', True):
                    product_data = apply_to_product_dict(product_data)
                ret['product'] = product_data
                ret['baseProduct'] = None
            ret['productId'] = instance.product.id
        else:
            ret['product'] = None
            ret['productId'] = None
            ret['baseProduct'] = None
        ret['featured'] = bool(instance.featured)
        ret['showRates'] = bool(instance.show_rates)
        ret['availabilityStart'] = instance.availability_start
        ret['availabilityEnd'] = instance.availability_end
        ret['overrides'] = instance.overrides or {}
        ret['isCustomized'] = bool(instance.overrides)
        ret['createdAt'] = instance.created_at
        ret['updatedAt'] = instance.updated_at
        return ret

class AppSettingsSerializer(serializers.ModelSerializer):
    logo_url = serializers.SerializerMethodField()
    favicon_url = serializers.SerializerMethodField()
    login_background_image_url = serializers.SerializerMethodField()
    platform_banner_image_url = serializers.SerializerMethodField()
    
    class Meta:
        model = AppSettings
        fields = [
            'id',
            'platform_name',
            'address',
            'website',
            'email',
            'legal_form',
            'share_capital',
            'siren',
            'siret',
            'rcs',
            'vat_number',
            'publication_director',
            'hosting_provider',
            'dpo_contact',
            'consumer_mediator',
            'regulatory_mentions',
            'company_country',
            # Writable file fields (required for uploads)
            'logo',
            'favicon',
            'login_background_image',
            'platform_banner_image',
            # Read-only URL helpers for frontend consumption
            'logo_url',
            'favicon_url',
            'login_background_image_url',
            'platform_banner_image_url',
            'primary_color',
            'secondary_color',
            'accent_color',
            'otp_email_enabled',
            'otp_sms_enabled',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def get_logo_url(self, obj):
        request = self.context.get('request')
        return _get_media_url_for_field(request, obj.logo)

    def get_favicon_url(self, obj):
        request = self.context.get('request')
        return _get_media_url_for_field(request, obj.favicon)

    def get_login_background_image_url(self, obj):
        request = self.context.get('request')
        return _get_media_url_for_field(request, obj.login_background_image)

    def get_platform_banner_image_url(self, obj):
        request = self.context.get('request')
        return _get_media_url_for_field(request, obj.platform_banner_image)

    def to_representation(self, instance):
        """Replace raw MinIO URLs with proxy URLs so private bucket works (no Access Denied)."""
        data = super().to_representation(instance)
        request = self.context.get('request')
        # Override logo, favicon, etc. with proxy URLs - never expose raw MinIO URLs
        for field_name in ('logo', 'favicon', 'login_background_image', 'platform_banner_image'):
            if data.get(field_name) and isinstance(data[field_name], str):
                file_field = getattr(instance, field_name, None)
                proxy_url = _get_media_url_for_field(request, file_field)
                if proxy_url:
                    data[field_name] = proxy_url
        return data

class NewsPostSerializer(serializers.ModelSerializer):
    author = serializers.IntegerField(source='author_id', read_only=True, allow_null=True)
    authorName = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    imageUrl = serializers.SerializerMethodField()
    sourceName = serializers.CharField(source='source_name', required=False, allow_blank=True, default='')
    articleUrl = serializers.CharField(source='article_url', required=False, allow_blank=True, default='')
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = NewsPost
        fields = ['id', 'title', 'content', 'sourceName', 'articleUrl', 'image', 'imageUrl', 'author', 'authorName', 'published', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'createdAt', 'updatedAt', 'imageUrl', 'authorName', 'image', 'author']
    
    def get_authorName(self, obj):
        try:
            author = obj.author
        except Exception:
            return "Admin"
        if author:
            return f"{author.first_name} {author.last_name}".strip() or author.username
        return "Admin"

    def get_image(self, obj):
        return self.get_imageUrl(obj)
    
    def get_imageUrl(self, obj):
        request = self.context.get('request')
        try:
            return _get_media_url_for_field(request, getattr(obj, 'image', None))
        except Exception:
            return None

class ClientVerificationConfigSerializer(serializers.ModelSerializer):
    clientId = serializers.CharField(source='client.id', read_only=True)
    clientName = serializers.SerializerMethodField()
    stepsConfig = serializers.JSONField(source='steps_config', required=False)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ClientVerificationConfig
        fields = ['id', 'client', 'clientId', 'clientName', 'stepsConfig', 'createdAt', 'updatedAt']
        read_only_fields = ['id', 'client', 'createdAt', 'updatedAt', 'clientId', 'clientName']
    
    def get_clientName(self, obj):
        if obj.client:
            return f"{obj.client.fname} {obj.client.lname}".strip()
        return None
    
    def update(self, instance, validated_data):
        import logging
        logger = logging.getLogger(__name__)
        
        # Log what we received
        logger.info(f'Serializer update - validated_data keys: {list(validated_data.keys())}')
        logger.info(f'Serializer update - initial_data keys: {list(self.initial_data.keys()) if hasattr(self, "initial_data") else "N/A"}')
        
        # Explicitly handle stepsConfig -> steps_config mapping
        # Check validated_data first (after DRF processing)
        if 'steps_config' in validated_data:
            steps_config_data = validated_data.pop('steps_config')
            logger.info(f'Found steps_config in validated_data: {steps_config_data}')
            instance.steps_config = steps_config_data if steps_config_data is not None else {}
        # Also check initial_data in case DRF didn't process it (e.g., with partial=True)
        elif hasattr(self, 'initial_data') and 'stepsConfig' in self.initial_data:
            import json
            steps_config_data = self.initial_data.get('stepsConfig')
            logger.info(f'Found stepsConfig in initial_data: {steps_config_data}')
            if isinstance(steps_config_data, str):
                try:
                    steps_config_data = json.loads(steps_config_data)
                except Exception as e:
                    logger.error(f'Error parsing stepsConfig JSON: {e}')
                    steps_config_data = {}
            instance.steps_config = steps_config_data if steps_config_data is not None else {}
        else:
            logger.warning('Neither steps_config nor stepsConfig found in request data!')
        
        logger.info(f'Setting instance.steps_config to: {instance.steps_config}')
        
        # Call parent update for other fields
        result = super().update(instance, validated_data)
        logger.info(f'After save, instance.steps_config is: {instance.steps_config}')
        return result

class ClientDocumentSerializer(serializers.ModelSerializer):
    """Serializer pour les documents clients"""
    fileUrl = serializers.SerializerMethodField()
    uploadedByName = serializers.SerializerMethodField()
    documentType = serializers.CharField(source='document_type', required=False)
    transactionId = serializers.CharField(source='transaction.id', read_only=True, allow_null=True)
    productId = serializers.SerializerMethodField()
    productName = serializers.SerializerMethodField()
    uploadedBy = serializers.PrimaryKeyRelatedField(source='uploaded_by', read_only=True)
    documentCreatedOn = serializers.DateField(
        source='document_created_on', read_only=True, allow_null=True, format='%Y-%m-%d'
    )
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)
    updatedAt = serializers.DateTimeField(source='updated_at', read_only=True)
    
    class Meta:
        model = ClientDocument
        fields = [
            'id', 'name', 'documentType', 'file', 'fileUrl', 'description',
            'transactionId', 'productId', 'productName',
            'uploadedBy', 'uploadedByName', 'documentCreatedOn', 'createdAt', 'updatedAt',
        ]
        read_only_fields = [
            'id', 'documentCreatedOn', 'createdAt', 'updatedAt', 'uploadedBy', 'fileUrl', 'uploadedByName',
            'transactionId', 'productId', 'productName',
        ]
        extra_kwargs = {
            'transaction': {'write_only': True, 'required': False},
            'file': {'use_url': False, 'required': False, 'allow_null': True},
        }
    
    def get_fileUrl(self, obj):
        """Retourne l'URL du fichier (via proxy quand S3 pour éviter CORS)"""
        request = self.context.get('request')
        try:
            return _get_media_url_for_field(request, getattr(obj, 'file', None)) or ''
        except Exception:
            return ''
    
    def get_uploadedByName(self, obj):
        """Retourne le nom de l'utilisateur qui a uploadé le document"""
        try:
            uploaded_by = obj.uploaded_by
        except Exception:
            return ''
        if uploaded_by:
            return f"{uploaded_by.first_name} {uploaded_by.last_name}".strip() or uploaded_by.username
        return ''

    def get_productId(self, obj):
        return obj.product_id if getattr(obj, 'product_id', None) else None

    def get_productName(self, obj):
        p = getattr(obj, 'product', None)
        return p.name if p else ''
    
    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['documentType'] = getattr(instance, 'document_type', '') or ''
        try:
            ret['uploadedBy'] = instance.uploaded_by.id if instance.uploaded_by else None
        except Exception:
            ret['uploadedBy'] = None
        try:
            ret['transactionId'] = instance.transaction.id if instance.transaction else None
        except Exception:
            ret['transactionId'] = None
        ret['productId'] = instance.product_id if getattr(instance, 'product_id', None) else None
        try:
            ret['productName'] = instance.product.name if getattr(instance, 'product', None) else ''
        except Exception:
            ret['productName'] = ''
        ret['file'] = ret.get('fileUrl') or None
        return ret
    
    def create(self, validated_data):
        """Override create pour gérer documentType"""
        document_type = validated_data.pop('document_type', 'other')
        document = ClientDocument.objects.create(document_type=document_type, **validated_data)
        return document
    
    def update(self, instance, validated_data):
        """Override update pour gérer documentType"""
        document_type = validated_data.pop('document_type', None)
        if document_type is not None:
            instance.document_type = document_type
        return super().update(instance, validated_data)


class AppNotificationSerializer(serializers.ModelSerializer):
    """Serializer for in-app notifications (CRM and client)."""
    notificationType = serializers.CharField(source='notification_type', read_only=True)
    createdAt = serializers.DateTimeField(source='created_at', read_only=True)

    class Meta:
        model = AppNotification
        fields = ['id', 'notificationType', 'title', 'message', 'read', 'payload', 'createdAt']
        read_only_fields = ['id', 'notificationType', 'title', 'message', 'payload', 'createdAt']
