from django.db import models


class BusSchedule(models.Model):
    """The 白61 timetable from Toei's open data. One row, kept by bustime.schedule."""
    data = models.JSONField(null=True)
    fetched_at = models.DateTimeField(null=True)
    attempted_at = models.DateTimeField(null=True)

    def __str__(self):
        return f'白61, fetched {self.fetched_at}'
