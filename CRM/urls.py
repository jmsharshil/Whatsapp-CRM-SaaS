from django.urls import path
from CRM.META.campaign_views import *
from CRM.META.meta_status_views import *
from CRM.META.webhook_views import *
from CRM.META.waba_views import *
from CRM.META.client_views import *
from .views import *
from CRM.views import MetaConversationMessageListView, MetaDirectMessageSendView, MetaTemplateAnalyticsView, WhatsAppBusinessProfileView
from CRM.jmschatagents_views import *
from CRM.gigatel_views import GigatelDataExportView
import CRM.gigatel_views
from CRM.globestar_views import GlobestarDataAPIView
from CRM.trutaskfin_views import TrutaskfinDataAPIView, TrutaskfinLogOutboundAPIView
from CRM.navratri_views import NavratriRegistrationAPIView
from CRM.jms_campaign_views import JMSCampaignUploadView, JMSCampaignHistoryView, JMSCampaignListView, jms_campaign_ui_view, JMSCSVUploadView, JMSCSVListView
from CRM.icemake_views import IceMakeDataAPIView
from CRM.icemake_df_views import IceMakeDFDataAPIView
from CRM.ai4trades_views import Ai4TradesKBUploadAPIView, Ai4TradesMessagesAPIView, Ai4TradesSendTemplateAPIView
from CRM.jaivik_utils import (
    jaivik_lists_view,
    jaivik_list_detail_view,
    jaivik_list_contacts_view,
    jaivik_list_contact_delete_view,
)

urlpatterns = [

    # Dedicated Gigatel Webhook
    path('api/gigatel/webhook/', CRM.gigatel_views.WebhookView.as_view(), name="gigatel-webhook-dedicated"),

    # Old webhook path → now uses multi-tenant WhatsAppWebhookView
    path('webhook/', WhatsAppWebhookView.as_view(), name="webhook"),

    # path('', home, name='home'),


    path("api/industry/dashboard/",                              dashboard_summary,       name="industry_dashboard"),
    path("api/industry/customers/",                              customer_list,           name="industry_customer_list"),
    path("api/industry/customers/<str:phone>/",                  customer_detail,         name="industry_customer_detail"),
    path("api/industry/conversations/",                          conversation_list,       name="industry_conversation_list"),
    path("api/industry/conversations/<int:conversation_id>/messages/", conversation_messages, name="industry_conversation_messages"),
    path("api/v1/conversations/<int:conversation_id>/messages/", MetaConversationMessageListView.as_view()),
    path("api/send-direct-message/", MetaDirectMessageSendView.as_view(), name="send-direct-message"),
    path("api/industry/messages/recent/",                        recent_messages,         name="industry_recent_messages"),
    path("api/industry/analytics/messages/",                     analytics_messages,      name="industry_analytics_messages"),
    path("api/industry/analytics/customers/",                    analytics_customers,     name="industry_analytics_customers"),
    path("api/industry/search/",                                 global_search,           name="industry_search"),


    path("api/sync-tech-provider-waba/",SyncTechProviderWabaView.as_view()),
    path("api/signup/", SignUpView.as_view()),

    # ── Auth ──────────────────────────────────────────────────────────────────
    path("api/auth/login/", LoginView.as_view()),
    path("api/auth/verify-otp/", VerifyLoginOTPView.as_view()),
    path("api/auth/resend-otp/", ResendLoginOTPView.as_view()),
    path("api/auth/logout/", LogoutView.as_view()),
    path("api/auth/reset-pin/send-code/", ResetPinSendCodeView.as_view()),
    path("api/auth/reset-pin/verify-code/", ResetPinVerifyView.as_view()),

    # ── Current user profile ──────────────────────────────────────────────────
    path("api/user/me/", UserMeView.as_view()),
    path("api/customer/",MetaCustomerListView.as_view()),

    # ── Organization ──────────────────────────────────────────────────────────
    path("api/organization/",                  OrganizationCreateView.as_view()),
    path("api/organization/members/",          OrganizationMemberCreateView.as_view()),
    path("api/organization/members/list/",     OrganizationMemberListView.as_view()),
    path("api/organization/members/<int:pk>/", OrganizationMemberDetailView.as_view()),

    # ── Meta / WhatsApp Embedded Signup ───────────────────────────────────────
    path("api/meta/embedded-signup/start/", EmbeddedSignupView.as_view()),
    path("api/meta/waba/status/",           WABAStatusView.as_view()),
    path("api/meta/waba/disconnect/",       WABADisconnectView.as_view()),

    # ── Analytics ─────────────────────────────────────────────────────────────
    path("api/analytics/", MetaDashboardAPIView.as_view()),
    path("api/analytics/pricing/", MetaPricingAnalyticsAPIView.as_view(), name="analytics-pricing"),

    # ── Templates ─────────────────────────────────────────────────────────────
    path("api/templates/",               TemplateListCreateView.as_view(), name="template-list-create"),
    path("api/templates/sync-all/",      TemplateSyncAllView.as_view(),    name="template-sync-all"),
    path("api/templates/<int:pk>/",      TemplateDetailView.as_view(),     name="template-detail"),
    path("api/templates/<int:pk>/sync/", TemplateSyncView.as_view(),       name="template-sync"),
        path("api/waba/business-profile/", WhatsAppBusinessProfileView.as_view(), name="waba-business-profile"),
path("api/templates/analytics/",     MetaTemplateAnalyticsView.as_view(), name="template-analytics"),

    # ── Campaigns ─────────────────────────────────────────────────────────────
    path("api/campaigns/",          CampaignListCreateView.as_view(), name="campaign-list-create"),
    path("api/campaigns/<int:pk>/", CampaignDetailView.as_view(),     name="campaign-detail"),

    path("api/leads-prospects/", LeadsProspectsView.as_view(), name="leads-prospects"),
    path("api/webhook/whatsapp/", WhatsAppWebhookView.as_view(), name="whatsapp-webhook"),
    path("api/meta/account-status/",WhatsAppAccountStatusView.as_view(),name="meta-account-status"),

    path("api/techprovider/clients/",          TechProviderClientListView.as_view()),
    path("api/techprovider/clients/<int:pk>/", TechProviderClientDetailView.as_view()),
    path("api/techprovider/audit-logs/",       TechProviderAuditLogListView.as_view(), name="techprovider-audit-logs"),
    path("api/techprovider/clients/<int:pk>/audit-logs/", TechProviderAuditLogListView.as_view(), name="techprovider-client-audit-logs"),
    
    path("api/meta-registration/", ClientMetaRegistrationView.as_view()),
    path("api/techprovider/clients/<int:pk>/meta-registration/", TechProviderMetaRegistrationView.as_view()),
    
    # ── Gigatel Export ────────────────────────────────────────────────────────
    path("api/gigatel/", GigatelDataExportView.as_view(), name="gigatel-export"),
    
    # ── Globestar ─────────────────────────────────────────────────────────────
    path("api/globestar/data/", GlobestarDataAPIView.as_view(), name="globestar-data"),

    # ── Trutaskfin ────────────────────────────────────────────────────────────
    path("api/trutaskfin/data/", TrutaskfinDataAPIView.as_view(), name="trutaskfin-data"),
    path("api/trutaskfin/log-outbound/", TrutaskfinLogOutboundAPIView.as_view(), name="trutaskfin-log-outbound"),

    # ── Ice Make ──────────────────────────────────────────────────────────────
    path("api/icemake/data/", IceMakeDataAPIView.as_view(), name="icemake-data"),
    path("api/icemake-df/data/", IceMakeDFDataAPIView.as_view(), name="icemake-df-data"),
    
    # ── Jaivik Bot ──────────────────────────────────────────────────────────
    path("jaivik-template/", jaivik_template_view, name="jaivik-template-view"),
    path("jaivik-preview/", jaivik_preview_view, name="jaivik-preview-view"),
    path("jaivik-campaign/", jaivik_campaign_view, name="jaivik-campaign-view"),
    path("jaivik-upload-csv/", jaivik_upload_csv_view, name="jaivik-upload-csv-view"),
    path("api/jaivik/history/", jaivik_history_api, name="jaivik-history-api"),

    # ── Jaivik Contact Lists ──────────────────────────────────────────────────
    path("api/jaivik/lists/", jaivik_lists_view, name="jaivik-lists"),
    path("api/jaivik/lists/upload/", jaivik_lists_view, name="jaivik-lists-upload"),
    path("api/jaivik/lists/<int:pk>/", jaivik_list_detail_view, name="jaivik-list-detail"),
    path("api/jaivik/lists/<int:pk>/contacts/", jaivik_list_contacts_view, name="jaivik-list-contacts"),
    path("api/jaivik/lists/<int:pk>/contacts/<int:contact_id>/", jaivik_list_contact_delete_view, name="jaivik-list-contact-delete"),
    
    # ── Navratri ──────────────────────────────────────────────────────────────
    path("api/navratri/register/", NavratriRegistrationAPIView.as_view(), name="navratri-register"),
    
    # ── JMS CSV Campaign ──────────────────────────────────────────────────────
    path("jmstechnova/", jms_campaign_ui_view, name="campaign-ui"),
    path("api/v1/jms/csv/upload/", JMSCSVUploadView.as_view(), name="jms-csv-upload"),
    path("api/v1/jms/csv/list/", JMSCSVListView.as_view(), name="jms-csv-list"),
    path("api/v1/jms/campaign/upload/", JMSCampaignUploadView.as_view(), name="jms-campaign-upload"),
    path("api/v1/jms/campaign/history/", JMSCampaignListView.as_view(), name="jms-campaign-history-list"),
    path("api/v1/jms/campaign/history/<str:campaign_id>/", JMSCampaignHistoryView.as_view(), name="jms-campaign-history-detail"),
    
    # ── Ai4Trades Knowledgebase & APIs ─────────────────────────────────────────
    path("api/ai4tradeskb", Ai4TradesKBUploadAPIView.as_view(), name="ai4trades-kb-upload"),
    path("api/ai4trades/messages/", Ai4TradesMessagesAPIView.as_view(), name="ai4trades-messages"),
    path("api/ai4trades/send-template/", Ai4TradesSendTemplateAPIView.as_view(), name="ai4trades-send-template"),
]
