from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0005_submittoken'),
    ]

    operations = [
        migrations.CreateModel(
            name='ListPreference',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('section', models.CharField(max_length=40)),
                ('query', models.CharField(blank=True, max_length=2000)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                           related_name='list_preferences', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'Вид списка пользователя',
                'verbose_name_plural': 'Виды списков пользователей',
                'constraints': [models.UniqueConstraint(fields=('user', 'section'),
                                                        name='list_preference_user_section')],
            },
        ),
    ]
