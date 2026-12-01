from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import *
# Register your models here.

class CustomUserAdmin(BaseUserAdmin):
    list_display = ('email', 'full_name', 'is_staff', 'is_active', 'token_version')
    list_filter = ('is_staff', 'is_active')
    fieldsets = (
        (None, {'fields': ('email', 'password')}),
        ('Personal info', {'fields': ('full_name',)}),
        ('Security', {'fields': ('token_version',)}),
        ('Permissions', {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')}),
    )
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('email', 'full_name', 'password1', 'password2', 'is_staff', 'is_active'),
        }),
    )
    search_fields = ('email', 'full_name')
    ordering = ('email',)
    actions = ['force_logout_users']

    @admin.action(description='Force logout selected users from all devices')
    def force_logout_users(self, request, queryset):
        for user in queryset:
            user.token_version = (user.token_version or 0) + 1
            user.save(update_fields=['token_version'])
        self.message_user(request, f"Logged out {queryset.count()} user(s) from all devices.")

class CustomerAdmin(admin.ModelAdmin):
    search_fields = ['phone', 'name']
    list_display = ['name', 'phone']

admin.site.register(Customer, CustomerAdmin)
admin.site.register(Message)
admin.site.register(Conversation)
admin.site.register(User, CustomUserAdmin)
admin.site.register(EmailVerificationCode)
admin.site.register(Organization)
admin.site.register(OrganizationMember)
admin.site.register(WABAAccount)
admin.site.register(ClientAccount)
admin.site.register(ClientMember)
admin.site.register(Template)
admin.site.register(ConversationState)
admin.site.register(Campaign)
admin.site.register(CampaignRecipient)

admin.site.register(WhatsAppMessage)
admin.site.register(WhatsAppSession)

# Other remaining models
admin.site.register(Document)
admin.site.register(ChatSession)
admin.site.register(ChatMessage)
admin.site.register(NavratriRegistration)


admin.site.register(MetaRegistrationDetails)

# Avantika Models
admin.site.register(AvantikaContact)
admin.site.register(AvantikaTemplate)

class AvantikaCampaignHistoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'phone', 'template', 'campaign_run_id', 'status']
    search_fields = ['name', 'phone', 'campaign_run_id']
    list_filter = ['status', 'template']

admin.site.register(AvantikaCampaignHistory, AvantikaCampaignHistoryAdmin)


class AuditLogAdmin(admin.ModelAdmin):
    list_display = ['created_at', 'client_display', 'category', 'action', 'method', 'status_code', 'actor_email', 'ip_address', 'device', 'path']
    list_filter = ['category', 'method', 'status_code', 'client', 'tech_provider', 'created_at']
    search_fields = ['actor_email', 'action', 'path', 'client__name', 'tech_provider__name', 'ip_address', 'device', 'status_code']
    readonly_fields = [
        'tech_provider', 'client', 'actor', 'actor_email', 'action', 'category',
        'method', 'path', 'status_code', 'ip_address', 'device', 'user_agent', 'metadata', 'created_at',
    ]
    ordering = ['-created_at']

    @admin.display(description='Client / Provider', ordering='client__name')
    def client_display(self, obj):
        if obj.client:
            return obj.client.name
        if obj.tech_provider:
            return f"TechProvider ({obj.tech_provider.name})"
        return "System / Anonymous"

admin.site.register(AuditLog, AuditLogAdmin)


class LoginOTPAdmin(admin.ModelAdmin):
    list_display = ['user', 'is_used', 'attempts', 'created_at', 'expires_at']
    list_filter = ['is_used', 'created_at']
    search_fields = ['user__email']
    readonly_fields = ['user', 'code', 'created_at', 'expires_at', 'is_used', 'attempts']
    ordering = ['-created_at']


admin.site.register(LoginOTP, LoginOTPAdmin)