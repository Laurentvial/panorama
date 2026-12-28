from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0149_client_show_term_gains_db_default'),
    ]

    operations = [
        migrations.AlterField(
            model_name='appsettings',
            name='company_country',
            field=models.CharField(
                max_length=2,
                choices=[
                    ('FR', 'France'),
                    ('BE', 'Belgique'),
                    ('LU', 'Luxembourg'),
                    ('CH', 'Suisse'),
                    ('GR', 'Grèce'),
                    ('GB', 'Royaume-Uni'),
                ],
                default='FR',
            ),
        ),
    ]
