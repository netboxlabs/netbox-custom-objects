from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('netbox_custom_objects', '0023_merge_20261026_1850'),
    ]

    operations = [
        migrations.AlterField(
            model_name='customobjecttypefield',
            name='validation_maximum',
            field=models.DecimalField(
                blank=True,
                decimal_places=4,
                help_text='Maximum allowed value (for numeric fields)',
                max_digits=23,
                null=True,
                verbose_name='maximum value',
            ),
        ),
        migrations.AlterField(
            model_name='customobjecttypefield',
            name='validation_minimum',
            field=models.DecimalField(
                blank=True,
                decimal_places=4,
                help_text='Minimum allowed value (for numeric fields)',
                max_digits=23,
                null=True,
                verbose_name='minimum value',
            ),
        ),
    ]
