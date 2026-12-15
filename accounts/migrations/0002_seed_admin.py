from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import migrations


def seed_admin(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    email = settings.ADMIN_EMAIL.strip().lower()
    if not User.objects.filter(email=email).exists():
        User.objects.create(
            email=email, full_name="Quản trị viên", role="admin", password=make_password(settings.ADMIN_PASSWORD)
        )


class Migration(migrations.Migration):
    dependencies = [("accounts", "0001_initial")]
    operations = [migrations.RunPython(seed_admin, migrations.RunPython.noop)]
