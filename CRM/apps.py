from django.apps import AppConfig


class CrmConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'CRM'

    def ready(self):
        from CRM.META.meta_security import install_meta_appsecret_proof_hook
        install_meta_appsecret_proof_hook()
