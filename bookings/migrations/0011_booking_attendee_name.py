from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0010_emergency_intervals")]
    operations = [
        migrations.AddField(
            model_name="booking",
            name="attendee_name",
            field=models.CharField(max_length=80, blank=True, default=""),
        ),
    ]
