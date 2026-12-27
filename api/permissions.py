from rest_framework import permissions
from rest_framework.exceptions import PermissionDenied
from .i18n import rmsg


def get_user_role(user):
    if not user or not user.is_authenticated:
        return 'anonymous'
    if user.is_superuser:
        return 'developer'
    if hasattr(user, 'profile') and user.profile and user.profile.role:
        return user.profile.role
    return 'staff'


class RoleBasedAccessPermission(permissions.BasePermission):
    """
    3-Tier Role-Based Access Control:
    1. 'developer': Full unrestricted access (GET, POST, PUT, PATCH, DELETE) across all resources including invoice edit/delete.
    2. 'admin':
       - Full access across all modules (parties, products, expenses, banks, hawlats, settings, users, etc.).
       - Can create new transactions/invoices (POST) and view them (GET).
       - STRICTLY FORBIDDEN from deleting (DELETE) transactions/invoices.
    3. 'staff':
       - Read-only access (SAFE_METHODS: GET, HEAD, OPTIONS) on all resources.
       - CANNOT create (POST), edit (PUT/PATCH), or delete (DELETE) anything (View Only).
    """
    message = 'আপনার এই কাজটি করার পর্যাপ্ত অনুমতি নেই।'

    def has_permission(self, request, view):
        # Allow OPTIONS requests freely for CORS
        if request.method == 'OPTIONS':
            return True

        if not request.user or not request.user.is_authenticated:
            return False

        role = get_user_role(request.user)

        # 0. Portal roles (customer / engineer) are strictly blocked from all main ERP APIs
        if role in ('customer', 'engineer'):
            raise PermissionDenied(
                rmsg(
                    request,
                    'পোর্টাল অ্যাকাউন্ট থেকে মূল ERP মডিউলে প্রবেশের অনুমতি নেই।',
                    'Portal accounts are not allowed to access the main ERP modules.',
                )
            )

        # 1. Developer (Super Admin) has unrestricted access
        if role == 'developer':
            return True

        # Check Tenant Shop subscription / active lock for non-developer users
        profile = getattr(request.user, 'profile', None)
        shop = getattr(profile, 'shop', None) if profile else None
        if shop and not shop.is_subscription_valid:
            path = getattr(request, 'path', '') or ''
            if not (path.startswith('/api/auth/') or (path.startswith('/api/settings/') and request.method in permissions.SAFE_METHODS)):
                if not shop.is_active:
                    raise PermissionDenied(
                        rmsg(
                            request,
                            'আপনার দোকানের অ্যাক্সেস সাময়িকভাবে বন্ধ করা হয়েছে। অনুগ্রহ করে অ্যাডমিনের সাথে যোগাযোগ করুন।',
                            'Your shop access has been temporarily suspended. Please contact the administrator.',
                        )
                    )
                raise PermissionDenied(
                    rmsg(
                        request,
                        'আপনার ফ্রি ট্রায়াল / সাবস্ক্রিপশনের মেয়াদ শেষ হয়েছে। অনুগ্রহ করে সাবস্ক্রিপশন পেজ থেকে প্ল্যান নবায়ন করুন।',
                        'Your free trial / subscription has expired. Please renew your plan from the Subscription page.',
                    )
                )

        # 2. Staff is strictly read-only across the entire system
        if role == 'staff':
            if request.method in permissions.SAFE_METHODS:
                return True
            raise PermissionDenied(
                rmsg(
                    request,
                    'স্টাফ হিসেবে আপনার কোনো তথ্য তৈরি, পরিবর্তন বা মুছে ফেলার অনুমতি নেই (শুধুমাত্র দেখার অনুমতি রয়েছে)।',
                    'As a Staff user, you do not have permission to create, edit, or delete records (view-only access).',
                )
            )

        # 3. Manager restrictions (cannot modify shop settings)
        if role == 'manager':
            view_name = getattr(view, 'basename', '') or getattr(view, '__class__', {}).__name__.lower()
            is_settings = 'setting' in str(view_name).lower() or getattr(view, 'is_settings_view', False)
            if is_settings and request.method not in permissions.SAFE_METHODS:
                raise PermissionDenied(
                    rmsg(
                        request,
                        'শুধুমাত্র অ্যাডমিন বা ডেভেলপার দোকানের সেটিংস পরিবর্তন করতে পারবেন।',
                        'Only Admin or Developer users can modify shop settings.',
                    )
                )
            return True

        # 4. Admin permissions
        if role == 'admin':
            view_name = getattr(view, 'basename', '') or getattr(view, '__class__', {}).__name__.lower()
            is_transaction = 'transaction' in str(view_name).lower() or getattr(view, 'is_transaction_view', False)

            if is_transaction:
                # Admin can view (GET) and create (POST) invoices / transactions
                if request.method in permissions.SAFE_METHODS or request.method == 'POST':
                    return True

                # Admin CANNOT delete any invoice or transaction (Developer only)
                if request.method == 'DELETE':
                    raise PermissionDenied(
                        rmsg(
                            request,
                            'ইনভয়েস বা লেনদেন মুছে ফেলার (Delete) অনুমতি শুধুমাত্র ডেভেলপার (Developer) এর রয়েছে।',
                            'Only Developer accounts have permission to delete invoices or transactions.',
                        )
                    )

                # For PUT / PATCH: Admin and Developer can edit invoices / transactions
                return True

            # For all other resources, Admin has full access
            return True

        return True

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False

        role = get_user_role(request.user)

        if role in ('customer', 'engineer'):
            raise PermissionDenied(
                rmsg(
                    request,
                    'পোর্টাল অ্যাকাউন্ট থেকে মূল ERP মডিউলে প্রবেশের অনুমতি নেই।',
                    'Portal accounts are not allowed to access the main ERP modules.',
                )
            )

        if role == 'developer':
            return True

        if role == 'staff':
            if request.method in permissions.SAFE_METHODS:
                return True
            raise PermissionDenied(
                rmsg(
                    request,
                    'স্টাফ হিসেবে আপনার কোনো তথ্য পরিবর্তন বা মুছে ফেলার অনুমতি নেই।',
                    'As a Staff user, you do not have permission to edit or delete records.',
                )
            )

        if role == 'manager':
            view_name = getattr(view, 'basename', '') or getattr(view, '__class__', {}).__name__.lower()
            is_settings = 'setting' in str(view_name).lower() or getattr(view, 'is_settings_view', False)
            if is_settings and request.method not in permissions.SAFE_METHODS:
                raise PermissionDenied(
                    rmsg(
                        request,
                        'শুধুমাত্র অ্যাডমিন বা ডেভেলপার দোকানের সেটিংস পরিবর্তন করতে পারবেন।',
                        'Only Admin or Developer users can modify shop settings.',
                    )
                )
            return True

        if role == 'admin':
            view_name = getattr(view, 'basename', '') or getattr(view, '__class__', {}).__name__.lower()
            is_transaction = 'transaction' in str(view_name).lower() or getattr(view, 'is_transaction_view', False)

            if is_transaction:
                action = getattr(view, 'action', '')
                if request.method in permissions.SAFE_METHODS:
                    return True
                if action == 'approve' and request.method == 'POST':
                    return True
                if request.method == 'DELETE':
                    raise PermissionDenied(
                        rmsg(
                            request,
                            'ইনভয়েস বা লেনদেন মুছে ফেলার (Delete) অনুমতি শুধুমাত্র ডেভেলপার (Developer) এর রয়েছে।',
                            'Only Developer accounts have permission to delete invoices or transactions.',
                        )
                    )

                return True

            return True

        return True


class IsAdminUserOnly(permissions.BasePermission):
    """
    Permission class allowing only Admin and Developer users (e.g. for user management).
    """
    message = 'শুধুমাত্র অ্যাডমিন ও ডেভেলপার এই কাজটি করার অনুমতি প্রাপ্ত।'

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        role = get_user_role(request.user)
        if role in ['developer', 'admin'] or request.user.is_superuser:
            return True
        raise PermissionDenied(
            rmsg(
                request,
                'শুধুমাত্র অ্যাডমিন ও ডেভেলপার এই কাজটি করার অনুমতি প্রাপ্ত।',
                'Only Admin and Developer users are authorized for this action.',
            )
        )
