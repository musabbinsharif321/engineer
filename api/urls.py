from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    ShopSettingsViewSet,
    PartyViewSet,
    CustomerSiteViewSet,
    CategoryViewSet,
    ProductViewSet,
    BankViewSet,
    TransactionViewSet,
    ExpenseCategoryViewSet,
    ExpenseViewSet,
    HawlatViewSet,
    DashboardStatsView,
    LoginView,
    MeView,
    LogoutView,
    SendRegistrationOTPView,
    SendPasswordResetOTPView,
    ResetPasswordWithOTPView,
    RegisterShopView,
    TenantShopViewSet,
    UserManagementViewSet,
    BackupTriggerView,
    BackupStatusView,
    SyncHasanahSubscriptionView,
    SubscriptionPlanConfigView,
    AssistantLiveContextView,
    PortalMeView
)

router = DefaultRouter()
router.register(r'settings', ShopSettingsViewSet, basename='settings')
router.register(r'parties', PartyViewSet, basename='party')
router.register(r'customer-sites', CustomerSiteViewSet, basename='customer-site')
router.register(r'categories', CategoryViewSet, basename='category')
router.register(r'products', ProductViewSet, basename='product')
router.register(r'banks', BankViewSet, basename='bank')
router.register(r'transactions', TransactionViewSet, basename='transaction')
router.register(r'expense-categories', ExpenseCategoryViewSet, basename='expense-category')
router.register(r'expenses', ExpenseViewSet, basename='expense')
router.register(r'hawlats', HawlatViewSet, basename='hawlat')
router.register(r'auth/users', UserManagementViewSet, basename='auth-users')
router.register(r'admin/shops', TenantShopViewSet, basename='admin-shops')

urlpatterns = [
    path('auth/login/', LoginView.as_view(), name='auth-login'),
    path('auth/send-registration-otp/', SendRegistrationOTPView.as_view(), name='auth-send-registration-otp'),
    path('auth/forgot-password/send-otp/', SendPasswordResetOTPView.as_view(), name='auth-forgot-password-send-otp'),
    path('auth/forgot-password/reset/', ResetPasswordWithOTPView.as_view(), name='auth-forgot-password-reset'),
    path('auth/register-shop/', RegisterShopView.as_view(), name='auth-register-shop'),
    path('auth/sync-hasanah/', SyncHasanahSubscriptionView.as_view(), name='auth-sync-hasanah'),
    path('auth/subscription-plans/', SubscriptionPlanConfigView.as_view(), name='auth-subscription-plans'),
    path('auth/me/', MeView.as_view(), name='auth-me'),
    path('auth/logout/', LogoutView.as_view(), name='auth-logout'),
    path('dashboard/stats/', DashboardStatsView.as_view(), name='dashboard-stats'),
    path('assistant/context/', AssistantLiveContextView.as_view(), name='assistant-context'),
    path('portal/me/', PortalMeView.as_view(), name='portal-me'),
    path('backup/trigger/', BackupTriggerView.as_view(), name='backup-trigger'),
    path('backup/status/', BackupStatusView.as_view(), name='backup-status'),
    path('', include(router.urls)),
]

