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

class ConversationAdmin(admin.ModelAdmin):
    list_display = ['id', 'customer', 'client', 'phone_number_id', 'status', 'created_at']
    list_filter = ['status', 'client', 'phone_number_id', 'created_at']
    search_fields = ['customer__name', 'customer__phone', 'phone_number_id', 'client__name', 'client_name']
    ordering = ['-created_at']


class MessageAdmin(admin.ModelAdmin):
    list_display = ['id', 'customer', 'direction', 'message_type', 'status', 'phone_number_id_display', 'client', 'timestamp']
    list_filter = ['direction', 'status', 'message_type', 'client', 'conversation__phone_number_id', 'timestamp']
    search_fields = ['customer__name', 'customer__phone', 'content', 'meta_message_id', 'conversation__phone_number_id', 'template_name']
    ordering = ['-timestamp']

    @admin.display(description='Phone Number ID', ordering='conversation__phone_number_id')
    def phone_number_id_display(self, obj):
        return obj.conversation.phone_number_id if obj.conversation else None


admin.site.register(Customer, CustomerAdmin)
admin.site.register(Message, MessageAdmin)
admin.site.register(Conversation, ConversationAdmin)
admin.site.register(User, CustomUserAdmin)
admin.site.register(EmailVerificationCode)
admin.site.register(Organization)
admin.site.register(OrganizationMember)
class WABAAccountAdmin(admin.ModelAdmin):
    list_display = ['organization', 'waba_id', 'phone_number_id', 'phone_number', 'status', 'has_token', 'updated_at']
    list_filter = ['status']
    search_fields = ['organization__name', 'waba_id', 'phone_number_id', 'phone_number']

    @admin.display(boolean=True, description='Token Set')
    def has_token(self, obj):
        return bool(obj.access_token and obj.access_token.strip())


class ClientAccountAdmin(admin.ModelAdmin):
    list_display = ['name', 'email', 'tech_provider', 'phone_number_id', 'phone_number', 'status', 'has_token', 'updated_at']
    list_filter = ['status', 'tech_provider']
    search_fields = ['name', 'email', 'waba_id', 'phone_number_id', 'phone_number']

    @admin.display(boolean=True, description='Token Set')
    def has_token(self, obj):
        return bool(obj.access_token and obj.access_token.strip())


class TemplateAdmin(admin.ModelAdmin):
    list_display = ['name', 'organization', 'category', 'language', 'status', 'is_active', 'updated_at']
    list_filter = ['status', 'category', 'language', 'is_active', 'organization']
    search_fields = ['name', 'template_id', 'organization__name']


admin.site.register(WABAAccount, WABAAccountAdmin)
admin.site.register(ClientAccount, ClientAccountAdmin)
admin.site.register(ClientMember)
admin.site.register(Template, TemplateAdmin)
admin.site.register(ConversationState)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ['id', 'name', 'organization', 'template_name', 'status', 'scheduled_at', 'total_count', 'sent_count', 'failed_count', 'created_at']
    list_filter = ['status', 'organization', 'scheduled_at', 'created_at']
    search_fields = ['name', 'template_name', 'organization__name']
    ordering = ['-created_at']
    actions = ['stop_selected_campaigns']

    @admin.action(description='Stop selected scheduled/running campaigns')
    def stop_selected_campaigns(self, request, queryset):
        updated = queryset.exclude(status__in=['completed', 'failed']).update(status='stopped')
        self.message_user(request, f"Stopped {updated} campaign(s). Queued/running batches will halt automatically.")


class CampaignRecipientAdmin(admin.ModelAdmin):
    list_display = ['id', 'campaign', 'phone_number', 'status', 'meta_message_id', 'sent_at']
    list_filter = ['status', 'campaign']
    search_fields = ['phone_number', 'meta_message_id', 'campaign__name']
    ordering = ['-id']


admin.site.register(Campaign, CampaignAdmin)
admin.site.register(CampaignRecipient, CampaignRecipientAdmin)

admin.site.register(WhatsAppMessage)
admin.site.register(WhatsAppSession)

# Other remaining models
admin.site.register(Document)
admin.site.register(ChatSession)
admin.site.register(ChatMessage)
admin.site.register(NavratriRegistration)


admin.site.register(MetaRegistrationDetails)

# Jaivik Models
admin.site.register(JaivikContactList)
admin.site.register(JaivikContact)
admin.site.register(JaivikTemplate)

class JaivikCampaignHistoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'phone', 'template', 'campaign_run_id', 'status']
    search_fields = ['name', 'phone', 'campaign_run_id']
    list_filter = ['status', 'template']

admin.site.register(JaivikCampaignHistory, JaivikCampaignHistoryAdmin)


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
