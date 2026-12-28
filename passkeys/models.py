from django.conf import settings
from django.db import models


class Passkey(models.Model):
    """The public half of a passkey. The private half never leaves the device."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    name = models.CharField(max_length=50)
    credential_id = models.CharField(max_length=1400, unique=True)  # base64url
    public_key = models.BinaryField()
    # Stays 0 on devices that share their passkeys.
    sign_count = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def __str__(self):
        return self.name
