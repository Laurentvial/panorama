import psycopg2
from django.contrib.auth.hashers import check_password

DSN = (
    "postgres://monese_5952:AT4SpA9wJ_wFzglAzB_OGBVO5nj3PB8eD_5lwu0eMfjTbzkuDFKBoBMhvqEjSrF7@"
    "monese-5952.postgresql.c.osc-fr1.scalingo-dbs.com:31581/monese_5952?sslmode=prefer"
)

conn = psycopg2.connect(DSN)
cur = conn.cursor()
cur.execute(
    "select id, username, is_active, is_staff, is_superuser, password "
    "from auth_user order by id"
)
rows = cur.fetchall()
print("auth_user count", len(rows))
for r in rows:
    print(r[0], r[1], "active", r[2], "staff", r[3], "super", r[4])

cur.execute(
    "select password from auth_user where username=%s",
    ("temp.admin@bourso-access.local",),
)
row = cur.fetchone()
if not row:
    print("temp user missing")
else:
    ok = check_password("TempAdmin2026!", row[0])
    print("temp password ok", ok)
conn.close()
