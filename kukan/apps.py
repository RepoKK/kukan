from django.apps import AppConfig


class kukanConfig(AppConfig):
    name = 'kukan'

    def ready(self):
        from kukan import login_limit  # noqa: F401  connects its signals
