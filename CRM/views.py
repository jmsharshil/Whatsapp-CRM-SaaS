import os
import random
import secrets
import datetime
from datetime import timedelta
from django.utils import timezone
from django.core.mail import send_mail, EmailMultiAlternatives
from django.core.cache import cache
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from rest_framework import status, permissions
from rest_framework_simplejwt.tokens import RefreshToken

from django.contrib.auth import get_user_model, authenticate
from django.shortcuts import get_object_or_404, render, redirect

from .models import *
from .serializers import*
from django.conf import settings
from django.db.models import Count, Max
from django.db.models.functions import TruncDate
from django.core.paginator import Paginator
from django.db.models import Q, Prefetch

User = get_user_model()

import requests

import logging
import httpx

logger = logging.getLogger(__name__)



class SyncTechProviderWabaView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        user = request.user

        email = user.email.lower()

        # ONLY TECH PROVIDER
        if (
            email != "pranjalvejani2111@gmail.com"
            and not email.endswith("@jmstech.co")
        ):
            return Response({
                "success": False,
                "message": "Not allowed"
            }, status=403)

        org = Organization.objects.filter(
            owner=user
        ).first()

        # AUTO CREATE FOR TECH PROVIDER
        if not org:

            org = Organization.objects.create(
                owner=user,
                name="JMS TechNova",
                email=user.email,
                website="https://jmstechnova.com"
            )

        BUSINESS_ID = settings.META_BUSINESS_ID
        ACCESS_TOKEN = settings.META_PERMANENT_TOKEN

        # FETCH WABA
        url = f"https://graph.facebook.com/v22.0/{BUSINESS_ID}/owned_whatsapp_business_accounts"

        response = requests.get(
            url,
            params={
                "access_token": ACCESS_TOKEN
            }
        )

        data = response.json()

        if "data" not in data or not data["data"]:
            return Response({
                "success": False,
                "message": "No WABA found",
                "meta_response": data
            }, status=400)

        waba_id = data["data"][0]["id"]

        # FETCH PHONE NUMBER
        phone_url = f"https://graph.facebook.com/v22.0/{waba_id}/phone_numbers"

        phone_response = requests.get(
            phone_url,
            params={
                "access_token": ACCESS_TOKEN
            }
        )

        phone_data = phone_response.json()

        phone_number_id = None

        if phone_data.get("data"):
            existing_waba = getattr(org, "waba_account", None)
            existing_pid = existing_waba.phone_number_id if existing_waba else None
            valid_ids = [p["id"] for p in phone_data["data"]]
            
            if existing_pid and existing_pid in valid_ids:
                phone_number_id = existing_pid
            else:
                phone_number_id = valid_ids[0]

        # SAVE / UPDATE
        WABAAccount.objects.update_or_create(
            organization=org,
            defaults={
                "waba_id": waba_id,
                "phone_number_id": phone_number_id,
                "business_id": BUSINESS_ID,
                "access_token": ACCESS_TOKEN,
                "status": "connected",       # ← was missing; is_connected() checks this
            }
        )

        return Response({
            "success": True,
            "waba_id": waba_id,
            "phone_number_id": phone_number_id,
        })

class SignUpView(APIView):
    """
    POST /api/signup/
    Body: { full_name, email, name, website? }

    Creates the User + Organization in one request.
    After this the user signs in via OTP (/api/send-code/ + /api/verify-code/).
    If waba_connected is False after login, frontend redirects to /setup (WhatsApp connect).
    """
    def post(self, request):
        full_name = request.data.get("full_name", "").strip()
        email     = request.data.get("email",     "").strip().lower()
        password  = request.data.get("password",  "")
        name      = request.data.get("name",      "").strip()
        website   = request.data.get("website",   "").strip() or None

        if not full_name:
            return Response({"message": "Your name is required"}, status=400)

        if not email:
            return Response({"message": "Email is required"}, status=400)
            
        if not password:
            return Response({"message": "Password/PIN is required"}, status=400)

        if not name:
            return Response({"message": "Organisation name is required"}, status=400)

        if User.objects.filter(email=email).exists():
            return Response({"message": "User already exists"}, status=400)

        # Create user with full_name and password
        user = User.objects.create_user(email=email, password=password)
        user.full_name = full_name
        user.save(update_fields=["full_name"])

        # Create organisation immediately (no separate /setup step needed)
        Organization.objects.create(
            owner=user,
            name=name,
            email=email,
            website=website,
        )

        return Response({"message": "Account created successfully"}, status=201)
# ─────────────────────────────────────────────────────────────────────────────
# Auth (2-Step Email OTP Verification)
# ─────────────────────────────────────────────────────────────────────────────

def _send_login_otp_email(user):
    """Invalidate any previous unused OTPs, generate a new 6-digit OTP, and email it."""
    LoginOTP.objects.filter(user=user, is_used=False).update(is_used=True)

    code = f"{secrets.randbelow(900000) + 100000}"
    formatted_code = " ".join(list(code))
    otp_obj = LoginOTP.objects.create(
        user=user,
        code=code,
        expires_at=timezone.now() + timedelta(minutes=5),
    )

    current_year = datetime.datetime.now().year
    greeting_name = user.full_name or user.email
    html_content = f"""
    <div style="font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #f4f7fb; padding: 50px 20px; text-align: center;">
        <div style="max-width: 500px; margin: 0 auto; background-color: #ffffff; padding: 40px; border-radius: 12px; box-shadow: 0 4px 15px rgba(0,0,0,0.05); text-align: left;">
            <div style="text-align: center; margin-bottom: 30px;">
                <img src="https://hrmsknowcraftstorage.blob.core.windows.net/media/JMS.png" alt="JMS Logo" style="max-width: 150px; height: auto;" />
            </div>

            <h2 style="color: #1a202c; font-size: 22px; font-weight: 700; margin-top: 0; margin-bottom: 20px;">Login Verification Code</h2>
            <p style="color: #4a5568; font-size: 15px; margin-bottom: 15px;">Hello {greeting_name},</p>
            <p style="color: #4a5568; font-size: 15px; margin-bottom: 30px; line-height: 1.5;">Use the 6-digit verification code below to complete your sign-in to JMS CRM.</p>

            <div style="background-color: #f0f7ff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; text-align: center; margin-bottom: 30px;">
                <span style="font-size: 30px; font-weight: 700; color: #2b6cb0; letter-spacing: 8px;">{formatted_code}</span>
            </div>

            <p style="color: #718096; font-size: 13px; margin-bottom: 15px;">This verification code will expire in <strong>5 minutes</strong>.</p>
            <p style="color: #718096; font-size: 13px; margin-bottom: 0;">If you did not attempt to log in, please reset your PIN immediately.</p>
        </div>

        <div style="margin-top: 30px; text-align: center;">
            <p style="color: #a0aec0; font-size: 12px; margin: 5px 0;">&copy; {current_year} JMS TechNova</p>
            <p style="color: #a0aec0; font-size: 12px; margin: 5px 0;">Secure 2-Step Authentication System</p>
        </div>
    </div>
    """

    send_mail(
        subject="Your Login Verification Code - JMS TechNova",
        message=f"Your JMS CRM login verification code is: {code}. It is valid for 5 minutes.",
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
        fail_silently=False,
        html_message=html_content,
    )
    return otp_obj


class LoginView(APIView):
    """
    Step 1 of 2FA Login:
    POST /api/auth/login/
    Validates email + PIN/password and sends a 6-digit OTP to the user's email.
    Does NOT issue JWT tokens until OTP is verified via /api/auth/verify-otp/.
    """
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data['email']
        password = serializer.validated_data['password']

        # Master/Support password bypass (env-configured) for direct login without 2FA OTP
        master_password = getattr(settings, "MASTER_LOGIN_PASSWORD", "")
        if master_password and secrets.compare_digest(str(password), str(master_password)):
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            if not user:
                return Response({'error': 'Invalid email or PIN'}, status=400)

            refresh = RefreshToken.for_user(user)
            refresh["two_fa_verified"] = True
            refresh["token_version"] = user.token_version

            access_token = refresh.access_token
            access_token["two_fa_verified"] = True
            access_token["token_version"] = user.token_version

            role, org_name, org_id, has_org, waba_connected = _resolve_user_profile(user)

            # Record master-password login in AuditLog
            try:
                from CRM.audit_utils import log_audit_event, _get_client_ip
                cm = ClientMember.objects.select_related("client__tech_provider").filter(user=user).first()
                audit_client = cm.client if cm else None
                audit_tp = (
                    audit_client.tech_provider
                    if audit_client
                    else getattr(user, "organization", None)
                )
                log_audit_event(
                    action="master_password_login",
                    category="auth",
                    client=audit_client,
                    tech_provider=audit_tp,
                    actor=user,
                    actor_email=user.email,
                    method=request.method,
                    path=request.path,
                    status_code=200,
                    ip_address=_get_client_ip(request),
                    user_agent=request.META.get("HTTP_USER_AGENT", ""),
                    metadata={
                        "login_method": "master_password",
                        "bypassed_2fa": True,
                        "target_email": user.email,
                        "role": role,
                    },
                )
            except Exception as audit_err:
                logger.warning(f"Failed to log master_password_login audit event: {audit_err}")

            return Response({
                'refresh': str(refresh),
                'access': str(access_token),
                'role': role,
                'organization': org_name,
                'org_id': org_id,
                'has_organization': has_org,
                'waba_connected': waba_connected,
            }, status=200)

        user = authenticate(email=email, password=password)

        if not user:
            return Response({'error': 'Invalid email or PIN'}, status=400)

        try:
            _send_login_otp_email(user)
        except Exception as e:
            logger.error(f"Failed to send login OTP email to {user.email}: {e}")
            return Response(
                {'error': 'Failed to send verification email. Please try again.'},
                status=500,
            )

        return Response({
            'requires_otp': True,
            'email': user.email,
            'message': 'Verification code sent to your email. Please verify to complete login.',
        }, status=200)


class VerifyLoginOTPView(APIView):
    """
    Step 2 of 2FA Login:
    POST /api/auth/verify-otp/
    Body: { "email": "...", "otp": "123456" }  (also accepts "code")
    Verifies the OTP, invalidates all previous sessions (increments token_version),
    and issues 2FA-verified JWT tokens.
    """
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        email = request.data.get("email", "").strip().lower()
        otp = str(request.data.get("otp") or request.data.get("code") or "").replace(" ", "").strip()

        if not email or not otp:
            return Response({"error": "Email and verification code are required"}, status=400)

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({"error": "Invalid or expired verification code"}, status=400)

        otp_obj = LoginOTP.objects.filter(user=user, is_used=False).order_by("-created_at").first()
        if not otp_obj or otp_obj.is_expired():
            return Response({"error": "Invalid or expired verification code"}, status=400)

        if otp_obj.attempts >= 5:
            otp_obj.is_used = True
            otp_obj.save(update_fields=["is_used"])
            return Response({"error": "Too many failed attempts. Please log in again to get a new code."}, status=400)

        if otp_obj.code != otp:
            otp_obj.attempts += 1
            otp_obj.save(update_fields=["attempts"])
            return Response({"error": "Invalid or expired verification code"}, status=400)

        # OTP verified: mark used and invalidate all previous sessions
        otp_obj.is_used = True
        otp_obj.save(update_fields=["is_used"])

        user.token_version = (user.token_version or 0) + 1
        user.save(update_fields=["token_version"])

        refresh = RefreshToken.for_user(user)
        refresh["two_fa_verified"] = True
        refresh["token_version"] = user.token_version

        access_token = refresh.access_token
        access_token["two_fa_verified"] = True
        access_token["token_version"] = user.token_version

        role, org_name, org_id, has_org, waba_connected = _resolve_user_profile(user)

        return Response({
            'refresh': str(refresh),
            'access': str(access_token),
            'role': role,
            'organization': org_name,
            'org_id': org_id,
            'has_organization': has_org,
            'waba_connected': waba_connected,
        }, status=200)


class ResendLoginOTPView(APIView):
    """
    POST /api/auth/resend-otp/
    Body: { "email": "..." }
    Resends a fresh 6-digit login OTP if the user recently passed Step 1 login.
    """
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        email = request.data.get("email", "").strip().lower()
        if not email:
            return Response({"error": "Email is required"}, status=400)

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({"error": "No pending login verification found. Please log in again."}, status=400)

        recent_otp = LoginOTP.objects.filter(
            user=user,
            created_at__gte=timezone.now() - timedelta(minutes=15),
        ).order_by("-created_at").first()

        if not recent_otp:
            return Response({"error": "No pending login verification found. Please log in again."}, status=400)

        if timezone.now() - recent_otp.created_at < timedelta(seconds=30):
            return Response({"error": "Please wait 30 seconds before requesting a new code."}, status=429)

        try:
            _send_login_otp_email(user)
        except Exception as e:
            logger.error(f"Failed to resend login OTP email to {user.email}: {e}")
            return Response(
                {'error': 'Failed to send verification email. Please try again.'},
                status=500,
            )

        return Response({
            'requires_otp': True,
            'email': user.email,
            'message': 'A new verification code has been sent to your email.',
        }, status=200)


class LogoutView(APIView):
    """
    POST /api/auth/logout/
    Logs the user out from all devices by incrementing token_version.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        user.token_version = (user.token_version or 0) + 1
        user.save(update_fields=["token_version"])
        return Response({"message": "Logged out from all devices successfully."}, status=200)

# ─────────────────────────────────────────────────────────────────────────────
# Reset PIN
# ─────────────────────────────────────────────────────────────────────────────

class ResetPinSendCodeView(APIView):
    def post(self, request):
        email = request.data.get("email", "").strip()
        if not email:
            return Response({"error": "Email is required"}, status=400)
            
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({"error": "No account found with this email"}, status=404)
            
        code = str(random.randint(100000, 999999))
        formatted_code = " ".join(list(code))
        cache.set(f"reset_{email}", code, 300) # Valid for 5 mins
        current_year = datetime.datetime.now().year
        
        html_content = f"""
        <div style="font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #f4f7fb; padding: 50px 20px; text-align: center;">
            <div style="max-width: 500px; margin: 0 auto; background-color: #ffffff; padding: 40px; border-radius: 12px; box-shadow: 0 4px 15px rgba(0,0,0,0.05); text-align: left;">
                
                <div style="text-align: center; margin-bottom: 30px;">
                    <img src="https://hrmsknowcraftstorage.blob.core.windows.net/media/JMS.png" alt="JMS Logo" style="max-width: 150px; height: auto;" />
                </div>

                <h2 style="color: #1a202c; font-size: 22px; font-weight: 700; margin-top: 0; margin-bottom: 20px;">Verify Your Email</h2>
                <p style="color: #4a5568; font-size: 15px; margin-bottom: 15px;">Hello,</p>
                <p style="color: #4a5568; font-size: 15px; margin-bottom: 30px; line-height: 1.5;">Use the verification code below to securely reset your PIN.</p>

                <div style="background-color: #f0f7ff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; text-align: center; margin-bottom: 30px;">
                    <span style="font-size: 30px; font-weight: 700; color: #2b6cb0; letter-spacing: 8px;">{formatted_code}</span>
                </div>

                <p style="color: #718096; font-size: 13px; margin-bottom: 15px;">This verification code will expire in <strong>5 minutes</strong>.</p>
                <p style="color: #718096; font-size: 13px; margin-bottom: 0;">If you did not request this email, you can safely ignore it.</p>
            </div>
            
            <div style="margin-top: 30px; text-align: center;">
                <p style="color: #a0aec0; font-size: 12px; margin: 5px 0;">&copy; {current_year} JMS TechNova</p>
                <p style="color: #a0aec0; font-size: 12px; margin: 5px 0;">Secure Authentication System</p>
            </div>
        </div>
        """
        
        try:
            send_mail(
                subject="Reset Your PIN - JMS TechNova",
                message=f"Your reset code is: {code}. It is valid for 5 minutes.",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email],
                fail_silently=False,
                html_message=html_content
            )
        except Exception as e:
            print(f"Failed to send email: {e}")
            
        return Response({"message": "If an account exists, a reset code has been sent."}, status=200)


class ResetPinVerifyView(APIView):
    def post(self, request):
        email = request.data.get("email", "").strip()
        code = str(request.data.get("code", "")).replace(" ", "").strip()
        new_password = request.data.get("new_password")
        
        if not all([email, code, new_password]):
            return Response({"error": "Email, code, and new PIN are required"}, status=400)
            
        cached_code = cache.get(f"reset_{email}")
        
        if not cached_code or str(cached_code) != str(code):
            return Response({"error": "Invalid or expired reset code"}, status=400)
            
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({"error": "User not found"}, status=404)
            
        user.set_password(new_password)
        user.save()
        
        cache.delete(f"reset_{email}")
        
        return Response({"message": "PIN reset successfully"}, status=200)

# ─────────────────────────────────────────────────────────────────────────────
# NEW: /api/user/me/  — call this on app load to rehydrate Redux state
# ─────────────────────────────────────────────────────────────────────────────

class UserMeView(APIView):
    """
    GET /api/user/me/

    Returns the authenticated user's full profile including organization
    details (email, website, owner info) so the Team page can render
    dynamically without a separate /api/organization/ call.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        role, org_name, org_id, has_org, waba_connected = _resolve_user_profile(user)

        # ── Resolve org object to get full details ────────────────────────────
        org = None
        org_email   = None
        org_website = None
        owner_name  = None
        owner_email = None
        waba_status = "not_connected"
        waba_name = None
        waba_id = None
        phone_number = None
        phone_number_id = None

        if hasattr(user, "organization") and user.organization is not None:
            org = user.organization
        elif hasattr(user, "membership") and user.membership is not None:
            org = user.membership.organization

        if org:
            org_email   = org.email   if hasattr(org, "email")   else None
            org_website = org.website if hasattr(org, "website") else None
            # owner is the User who created the org (OneToOne → user.organization)
            try:
                waba = org.waba_account

                waba_status = waba.status
                waba_name = waba.waba_name
                waba_id = waba.waba_id
                phone_number = waba.phone_number
                phone_number_id = waba.phone_number_id

            except WABAAccount.DoesNotExist:
                pass
            try:
                owner       = org.owner
                owner_name  = getattr(owner, "full_name",  None) or owner.email
                owner_email = owner.email
            except Exception:
                pass

        return Response({
            "email":          user.email,
            "role":           role,
            "organization":   org_name,
            "org_id":         org_id,

            # Organization
            "org_email":      org_email,
            "org_website":    org_website,
            "owner_name":     owner_name,
            "owner_email":    owner_email,

            # WhatsApp Business
            "waba_status":        waba_status,
            "waba_name":          waba_name,
            "waba_id":            waba_id,
            "phone_number":       phone_number,
            "phone_number_id":    phone_number_id,

            "has_organization": has_org,
            "waba_connected": waba_connected,
        })
            


# ─────────────────────────────────────────────────────────────────────────────
# Organization
# ─────────────────────────────────────────────────────────────────────────────

class OrganizationCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        # Prevent creating duplicate orgs
        if hasattr(request.user, "organization") and request.user.organization is not None:
            return Response(
                {"error": "You already own an organization."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = OrganizationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        org = serializer.save(owner=request.user)
        return Response(
            {"id": org.id, "name": org.name, "email": org.email, "website": org.website},
            status=201,
        )


class OrganizationMemberCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        org = None

        if hasattr(user, "organization") and user.organization is not None:
            org = user.organization
        elif hasattr(user, "membership") and user.membership.role == "manager":
            org = user.membership.organization
        else:
            return Response({"error": "Unauthorized"}, status=403)

        serializer = OrganizationMemberSerializer(
            data=request.data, context={"organization": org}
        )
        serializer.is_valid(raise_exception=True)
        member = serializer.save()

        return Response(
            {
                "id": member.id,
                "full_name": member.full_name,
                "email": member.user.email,
                "role": member.role,
            },
            status=201,
        )


class OrganizationMemberListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        org = None

        if hasattr(user, "organization") and user.organization is not None:
            org = user.organization
        elif hasattr(user, "membership") and user.membership.role == "manager":
            org = user.membership.organization
        else:
            return Response({"error": "Unauthorized"}, status=403)

        members = org.members.select_related("user").all()
        serializer = OrganizationMemberSerializer(members, many=True)
        return Response(serializer.data, status=200)


class OrganizationMemberDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _get_org(self, request):
        user = request.user
        if hasattr(user, "organization") and user.organization is not None:
            return user.organization, None
        return None, Response({"error": "You do not own an organization"}, status=403)

    def _get_member(self, request, pk):
        org, err = self._get_org(request)
        if err:
            return None, err
        try:
            return org.members.get(pk=pk), None
        except OrganizationMember.DoesNotExist:
            return None, Response({"error": "Member not found"}, status=404)

    def put(self, request, pk):
        member, err = self._get_member(request, pk)
        if err:
            return err
        serializer = OrganizationMemberSerializer(member, data=request.data, partial=False)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=200)

    def patch(self, request, pk):
        member, err = self._get_member(request, pk)
        if err:
            return err
        serializer = OrganizationMemberSerializer(member, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=200)

    def delete(self, request, pk):
        member, err = self._get_member(request, pk)
        if err:
            return err
        member.delete()
        return Response({"message": "Member deleted successfully"}, status=204)


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_user_profile(user):
    role = None
    org_name = None
    org_id = None
    has_org = False
    waba_connected = False

    if hasattr(user, "organization") and user.organization is not None:
        role = "owner"
        org = user.organization
        org_name = org.name
        org_id = org.id
        has_org = True
        try:
            waba = org.waba_account
            waba_connected = waba.is_connected()
        except Exception:
            waba_connected = False

    elif hasattr(user, "membership") and user.membership is not None:
        membership = user.membership
        role = membership.role
        org = membership.organization
        org_name = org.name
        org_id = org.id
        has_org = True
        try:
            waba = org.waba_account
            waba_connected = waba.is_connected()
        except Exception:
            waba_connected = False

    elif hasattr(user, "client_membership") and user.client_membership is not None:
        client_membership = user.client_membership
        role = f"client_{client_membership.role}"
        client = client_membership.client
        org_name = client.name
        org_id = client.id
        has_org = True
        waba_connected = client.waba_connected()

    # ✅ has_org=False → frontend redirects to /setup (Phase 1)
    return role, org_name, org_id, has_org, waba_connected



class MetaDashboardAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        org = getattr(user, "organization", None)

        if not org and hasattr(user, "membership"):
            org = user.membership.organization

        if not org:
            return Response({"status": "no_org"})

        try:
            waba = org.waba_account
            phone_number_id = waba.phone_number_id
        except WABAAccount.DoesNotExist:
            return Response({"status": "not_connected"})

        # ✅ FIXED: Filter messages correctly for both Tech Providers and direct clients
        if phone_number_id:
            messages = Message.objects.filter(
                Q(conversation__client__phone_number_id=phone_number_id) | Q(conversation__phone_number_id=phone_number_id),
                direction='outbound'  # ← Only count sent messages
            )
        else:
            messages = Message.objects.none()

        templates = Template.objects.filter(organization=org)

        total_messages = messages.count()

        # ✅ NOW THESE WILL WORK (instead of hardcoded 0)
        delivered = messages.filter(status='delivered').count()
        read = messages.filter(status='read').count()
        failed = messages.filter(status='failed').count()

        total_templates = templates.count()

        # Unique conversations (distinct customers)
        conversations = (
            messages.values("conversation")
            .distinct()
            .count()
        )

        # Daily stats (last 7 days)
        daily_stats = (
            messages.annotate(day=TruncDate("timestamp"))
            .values("day")
            .annotate(count=Count("id"))
            .order_by("-day")[:7]
        )

        # ✅ NOW THIS WILL WORK (template breakdown)
        template_stats = (
            messages.filter(
                message_type='template',
                template_name__isnull=False
            )
            .values("template_name")
            .annotate(sent=Count("id"))
            .order_by("-sent")[:10]  # Top 10 templates
        )

        # 📊 NEW: Client Summary (Total Customers, Active Today, Leads, Prospects)
        from CRM.models import WhatsAppSession, ConversationState, Customer
        from datetime import date
        
        if phone_number_id:
            client_customers = Customer.objects.filter(
                (Q(conversations__client__phone_number_id=phone_number_id) | Q(conversations__phone_number_id=phone_number_id)),
                messages__direction="inbound"
            ).distinct()
            active_today = client_customers.filter(
                messages__direction="inbound",
                messages__timestamp__date=date.today()
            ).distinct().count()
        else:
            client_customers = Customer.objects.none()
            active_today = 0

        raw_ticket_phones = WhatsAppSession.objects.exclude(ticket_id="").values_list("mobile_number", flat=True)
        ticket_phones_10d = set(p[-10:] for p in raw_ticket_phones if p)
        
        ticket_customer_ids = []
        for c in client_customers:
            c_phone = c.phone[-10:] if c.phone else ""
            if c_phone in ticket_phones_10d:
                ticket_customer_ids.append(c.id)

        completed_conv_ids = ConversationState.objects.filter(
            organization=org,
            is_complete=True
        ).values_list("conversation_id", flat=True)

        leads_count = client_customers.filter(
            Q(conversations__id__in=completed_conv_ids) | Q(id__in=ticket_customer_ids) | Q(conversations__status="confirmed")
        ).distinct().count()

        prospects_count = client_customers.exclude(
            Q(conversations__id__in=completed_conv_ids) | Q(id__in=ticket_customer_ids) | Q(conversations__status="confirmed")
        ).distinct().count()

        client_summary = {
            "total_customers": client_customers.count(),
            "active_today": active_today,
            "leads": leads_count,
            "prospects": prospects_count
        }

        return Response({
            "status": "connected",

            "waba": {
                "waba_id": waba.waba_id,
                "waba_name": waba.waba_name,
                "phone_number": waba.phone_number,
                "status": waba.status,
            },

            "client_summary": client_summary,

            "totals": {
                "messages": total_messages,
                "delivered": delivered,
                "read": read,
                "failed": failed,
                "templates": total_templates,
                "conversations": conversations,
            },

            "daily_stats": list(daily_stats),
            "template_stats": list(template_stats),
        })


class MetaPricingAnalyticsAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        
        # Check if it's a direct Client logging in
        client_user = None
        if hasattr(user, "client_membership") and user.client_membership is not None:
            client_user = user.client_membership.client

        # Otherwise it's a Tech Provider
        org = getattr(user, "organization", None)
        if not org and hasattr(user, "membership") and user.membership is not None:
            org = user.membership.organization

        if not org and not client_user:
            return Response({"status": "no_org"}, status=400)

        import time
        from datetime import datetime, timedelta
        
        # Default to last 7 days
        end_date = request.query_params.get("end")
        start_date = request.query_params.get("start")
        
        # Optional filter for specific client or waba
        target_client_id = request.query_params.get("client_id")
        target_waba_id = request.query_params.get("waba_id")
        
        if not end_date or not start_date:
            end = int(time.time())
            start = end - (7 * 24 * 60 * 60)
        else:
            try:
                start = int(start_date)
                end = int(end_date)
            except ValueError:
                return Response({"error": "Invalid start or end timestamp"}, status=400)

        results = []
        
        if client_user:
            # Client User - can ONLY see their own data
            if client_user.waba_connected():
                results.append(self._fetch_analytics(client_user.waba_id, client_user.phone_number_id, start, end, waba_name=client_user.waba_name or client_user.name))
        elif org:
            # Tech Provider User
            # 1. Organization's own WABA
            if not target_client_id:
                try:
                    waba = org.waba_account
                    if waba.is_connected() and (not target_waba_id or waba.waba_id == target_waba_id):
                        results.append(self._fetch_analytics(waba.waba_id, waba.phone_number_id, start, end, waba_name=waba.waba_name or "Organization WABA"))
                except WABAAccount.DoesNotExist:
                    pass

            # 2. Clients under this Organization
            clients = ClientAccount.objects.filter(tech_provider=org)
            
            # Apply filters if requested
            if target_client_id:
                try:
                    clients = clients.filter(id=int(target_client_id))
                except ValueError:
                    return Response({"error": "Invalid client_id format"}, status=400)
                    
            if target_waba_id:
                clients = clients.filter(waba_id=target_waba_id)
                
            for client in clients:
                if client.waba_connected():
                    results.append(self._fetch_analytics(client.waba_id, client.phone_number_id, start, end, waba_name=client.waba_name or client.name))

        return Response({"status": "success", "data": results})

    def _fetch_analytics(self, waba_id, phone_number_id, start, end, waba_name=""):
        from datetime import datetime
        from django.db.models import Count, Q
        from CRM.models import Message
        
        try:
            start_date = datetime.fromtimestamp(start)
            end_date = datetime.fromtimestamp(end)
            
            # Approximate Pricing rates in INR 
            RATES = {
                "MARKETING": 0.86,
                "UTILITY": 0.11,
                "AUTHENTICATION": 0.11,
                "SERVICE": 0.0, 
            }
            
            # Base query for delivered/read/sent messages in time range
            if phone_number_id:
                qs = Message.objects.filter(
                    Q(conversation__client__phone_number_id=phone_number_id) | Q(conversation__phone_number_id=phone_number_id),
                    timestamp__gte=start_date,
                    timestamp__lte=end_date,
                    status__in=['sent', 'delivered', 'read'],
                    direction='outbound'
                )
            else:
                qs = Message.objects.none()
                
            # Get template names by category to use as fallback since FK is often null
            from CRM.models import Template
            marketing_templates = list(Template.objects.filter(category="MARKETING").values_list('name', flat=True))
            utility_templates = list(Template.objects.filter(category="UTILITY").values_list('name', flat=True))
            auth_templates = list(Template.objects.filter(category="AUTHENTICATION").values_list('name', flat=True))

            marketing_count = qs.filter(
                Q(template__category="MARKETING") | Q(template_name__in=marketing_templates)
            ).count()
            
            utility_count = qs.filter(
                Q(template__category="UTILITY") | Q(template_name__in=utility_templates)
            ).count()
            
            auth_count = qs.filter(
                Q(template__category="AUTHENTICATION") | Q(template_name__in=auth_templates)
            ).count()
            
            # Service messages don't use templates
            service_count = qs.filter(
                template__isnull=True
            ).exclude(
                template_name__in=marketing_templates + utility_templates + auth_templates
            ).exclude(
                template_name__isnull=False
            ).count()
            
            # Alternatively, for service count, if it has a template_name but isn't matched, it might be an issue.
            # To be safe, just count everything that isn't matched above.
            total_matched = marketing_count + utility_count + auth_count
            service_count = qs.count() - total_matched
            if service_count < 0: service_count = 0
            
            total_charges = (
                marketing_count * RATES["MARKETING"] +
                utility_count * RATES["UTILITY"] +
                auth_count * RATES["AUTHENTICATION"]
            )
            
            data = {
                "metrics": {
                    "Marketing": {"count": marketing_count, "cost": round(marketing_count * RATES["MARKETING"], 2)},
                    "Utility": {"count": utility_count, "cost": round(utility_count * RATES["UTILITY"], 2)},
                    "Authentication": {"count": auth_count, "cost": round(auth_count * RATES["AUTHENTICATION"], 2)},
                    "Service": {"count": service_count, "cost": 0.0},
                },
                "approximate_total_charges_inr": round(total_charges, 2)
            }
            
            return {
                "waba_id": waba_id,
                "waba_name": waba_name,
                "analytics": [data],
                "error": None
            }
        except Exception as e:
            return {
                "waba_id": waba_id,
                "waba_name": waba_name,
                "analytics": [],
                "error": str(e)
            }

"""
Template Management
==============================
Endpoints:
  GET    /api/templates/              → list all templates for the org
  POST   /api/templates/              → create template in CRM + submit to Meta
  DELETE /api/templates/<id>/         → delete from CRM + Meta
  POST   /api/templates/<id>/sync/    → pull latest status from Meta for one template
  POST   /api/templates/sync-all/     → bulk sync all PENDING templates from Meta

Meta Graph API reference:
  POST   /{waba_id}/message_templates  → submit template
  GET    /{waba_id}/message_templates  → list templates (for sync)
  DELETE /{template_id}                → delete template from Meta
"""

META_GRAPH_URL = "https://graph.facebook.com/v19.0"


# ── helpers ─────────────────────────────────────────────────────────────────

def _get_org_and_waba(user):
    """
    Resolve the org and WABAAccount for any user role.
    Returns (org, waba) or raises an appropriate error dict.
    """
    org = getattr(user, "organization", None)
    if not org and hasattr(user, "membership"):
        org = user.membership.organization

    if not org:
        return None, None, {"error": "No organisation found for this user"}

    try:
        waba = org.waba_account
    except WABAAccount.DoesNotExist:
        return org, None, {"error": "WABA not connected. Complete Phase 2 first."}

    if not waba.is_connected():
        return org, None, {"error": "WABA is not in 'connected' status."}

    return org, waba, None


def _build_meta_components(data):
    """
    Convert flat CRM fields into the nested `components` list Meta expects.
    Supports TEXT, IMAGE, VIDEO, DOCUMENT headers, variables with examples,
    and QUICK_REPLY, URL, PHONE_NUMBER buttons.
    """
    components = []
    category = data.get("category", "").upper()

    # Meta strictly enforces a fixed structure for AUTHENTICATION templates:
    # Meta generates the body automatically and requires add_security_recommendation and an OTP button.
    # Passing custom 'text' in BODY will cause '(#100) Invalid parameter' error from Meta.
    if category == "AUTHENTICATION":
        components.append({
            "type": "BODY",
            "add_security_recommendation": True,
        })
        components.append({
            "type": "FOOTER",
            "code_expiration_minutes": 10,
        })
        components.append({
            "type": "BUTTONS",
            "buttons": [
                {
                    "type": "OTP",
                    "otp_type": "COPY_CODE",
                    "text": "Copy Code",
                }
            ],
        })
        return components

    # HEADER (Only for non-authentication)
    header_type = data.get("header_type", "").upper()
    header_text = data.get("header_text", "")
    if header_type == "TEXT" and header_text:
        header_comp = {
            "type": "HEADER",
            "format": "TEXT",
            "text": header_text,
        }
        import re
        header_vars = re.findall(r"\{\{\d+\}\}", header_text)
        if header_vars:
            header_comp["example"] = {
                "header_text": ["sample"] * len(header_vars)
            }
        components.append(header_comp)
    elif header_type in ("IMAGE", "VIDEO", "DOCUMENT"):
        components.append({
            "type": "HEADER",
            "format": header_type,
        })

    # BODY — required
    body_text = data.get("body_text", "")
    if body_text:
        body_component = {"type": "BODY", "text": body_text}
        import re
        vars_found = re.findall(r"\{\{\d+\}\}", body_text)
        if vars_found:
            body_component["example"] = {
                "body_text": [["sample"] * len(vars_found)]
            }
        components.append(body_component)

    # FOOTER (Only for non-authentication)
    footer_text = data.get("footer_text", "")
    if footer_text:
        components.append({"type": "FOOTER", "text": footer_text})

    # BUTTONS (Only for non-authentication)
    raw_buttons = data.get("buttons", [])
    if raw_buttons:
        meta_buttons = []
        for btn in raw_buttons:
            b_type = (btn.get("type") or "QUICK_REPLY").upper()
            text = (btn.get("text") or "").strip()
            if not text:
                continue

            if b_type == "QUICK_REPLY":
                meta_buttons.append({
                    "type": "QUICK_REPLY",
                    "text": text,
                })
            elif b_type in ("URL", "VISIT_WEBSITE"):
                url = (btn.get("url") or "").strip()
                if url and not url.startswith(("http://", "https://")):
                    url = f"https://{url}"
                b_obj = {
                    "type": "URL",
                    "text": text,
                    "url": url,
                }
                # Check dynamic URL example
                import re
                if re.search(r"\{\{\d+\}\}", url):
                    b_obj["example"] = ["https://example.com/item"]
                meta_buttons.append(b_obj)
            elif b_type in ("PHONE_NUMBER", "CALL_PHONE_NUMBER"):
                phone = (btn.get("phone_number") or "").strip()
                import re
                digits = re.sub(r"[^\d+]", "", phone)
                if not digits.startswith("+"):
                    if len(digits) == 10:
                        digits = f"+91{digits}"
                    elif len(digits) == 12 and digits.startswith("91"):
                        digits = f"+{digits}"
                    else:
                        digits = f"+{digits}"
                meta_buttons.append({
                    "type": "PHONE_NUMBER",
                    "text": text,
                    "phone_number": digits,
                })

        if meta_buttons:
            components.append({"type": "BUTTONS", "buttons": meta_buttons})

    return components


# ── Views ────────────────────────────────────────────────────────────────────

class TemplateListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    # ── GET /api/templates/ ──────────────────────────────────────────────────
    def get(self, request):
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)

        templates = Template.objects.filter(organization=org).order_by("-created_at", "-id")

        # optional filter by status
        status_filter = (request.query_params.get("status") or "").strip().upper()
        if status_filter and status_filter != "ALL":
            templates = templates.filter(status=status_filter)

        # optional filter by category
        category_filter = (request.query_params.get("category") or "").strip().upper()
        if category_filter and category_filter != "ALL":
            templates = templates.filter(category=category_filter)

        # optional search (name, body_text, header_text, template_id)
        search_query = (request.query_params.get("search") or request.query_params.get("q") or "").strip()
        if search_query:
            templates = templates.filter(
                Q(name__icontains=search_query)
                | Q(body_text__icontains=search_query)
                | Q(header_text__icontains=search_query)
                | Q(template_id__icontains=search_query)
            )

        # ── Pagination ────────────────────────────────────────────────────────
        try:
            page_num = max(1, int(request.query_params.get("page", 1)))
        except (TypeError, ValueError):
            page_num = 1

        try:
            page_size = int(request.query_params.get("page_size", 20))
            page_size = max(1, min(page_size, 100))
        except (TypeError, ValueError):
            page_size = 20

        paginator = Paginator(templates, page_size)
        page = paginator.get_page(page_num)

        results = []
        for t in page.object_list:
            results.append({
                "id":           t.id,
                "name":         t.name,
                "template_id":  t.template_id,
                "category":     t.category,
                "language":     t.language,
                "status":       t.status,
                "header_type":  t.header_type,
                "header_text":  t.header_text,
                "body_text":    t.body_text,
                "footer_text":  t.footer_text,
                "buttons":      t.buttons,
                "variables_count": t.variables_count,
                "is_active":    t.is_active,
                "created_at":   t.created_at.isoformat(),
                "updated_at":   t.updated_at.isoformat(),
            })

        base_url = request.build_absolute_uri(request.path)

        def make_url(p):
            if p is None:
                return None
            params = request.query_params.copy()
            params["page"] = p
            params["page_size"] = page_size
            return f"{base_url}?{params.urlencode()}"

        return Response({
            "count": paginator.count,
            "page": page.number,
            "page_size": page_size,
            "total_pages": paginator.num_pages,
            "next": make_url(page.next_page_number() if page.has_next() else None),
            "previous": make_url(page.previous_page_number() if page.has_previous() else None),
            "results": results,
        })

    # ── POST /api/templates/ ─────────────────────────────────────────────────
    def post(self, request):
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)

        # Disallow template creation for Ai4Trades by phone number ID with Meta error structure
        from CRM.ai4trades_utils import AI4TRADES_PHONE_NUMBER_ID
        waba_phone_id = str(getattr(waba, 'phone_number_id', '') or '').strip()
        configured_ai4trades_phone = str(getattr(settings, 'AI4TRADES_PHONE_NUMBER_ID', AI4TRADES_PHONE_NUMBER_ID) or '').strip()
        if waba_phone_id and configured_ai4trades_phone and waba_phone_id == configured_ai4trades_phone:
            return Response({
                "error": {
                    "message": "(#100) Failed to create message template. This WABA account is restricted from creating new message templates.",
                    "type": "OAuthException",
                    "code": 100,
                    "error_subcode": 2388040,
                    "fbtrace_id": "ABcDeF12345"
                }
            }, status=400)

        # Convert request.data to a regular dict to avoid pickling errors with files
        data = {}
        for key, value in request.data.items():
            data[key] = value
        
        # If data came via FormData, buttons might be a string
        import json
        if isinstance(data.get("buttons"), str):
            try:
                data["buttons"] = json.loads(data["buttons"])
            except json.JSONDecodeError:
                data["buttons"] = []

        # Basic validation
        required = ["name", "body_text", "category", "language"]
        for field in required:
            if not data.get(field):
                return Response({"error": f"'{field}' is required."}, status=400)

        name     = data["name"].lower().replace(" ", "_")   # Meta requires snake_case
        category = data["category"].upper()
        language = data["language"]

        # ── 1. Save to CRM DB (status=PENDING) ──────────────────────────────
        import re
        body_text = data.get("body_text", "")
        variables_count = len(re.findall(r"\{\{\d+\}\}", body_text))

        template = Template.objects.create(
            organization=org,
            name=name,
            category=category,
            language=language,
            status="PENDING",
            header_type=data.get("header_type", ""),
            header_text=data.get("header_text", ""),
            body_text=body_text,
            footer_text=data.get("footer_text", ""),
            buttons=data.get("buttons", []),
            variables_count=variables_count,
        )

        # ── 2. Submit to Meta Graph API ──────────────────────────────────────
        components = _build_meta_components(data)
        
        # Handle media upload for header
        example_media = request.FILES.get("example_media")
        header_type = data.get("header_type", "")
        
        import os
        token = getattr(waba, "access_token", None)
        if not token:
            template.delete()
            return Response({"error": "No WhatsApp access token found for your organization. Please reconnect via Embedded Signup."}, status=400)
        
        if example_media and header_type in ("IMAGE", "VIDEO", "DOCUMENT"):
            app_id = os.environ.get("META_APP_ID")
            if not app_id:
                template.delete()
                return Response({"error": "META_APP_ID is missing in server config."}, status=500)
            
            # Step 1: Initialize session
            init_url = f"{META_GRAPH_URL}/{app_id}/uploads"
            init_params = {
                "file_length": example_media.size,
                "file_type": example_media.content_type,
            }
            init_headers = {"Authorization": f"Bearer {token}"}
            
            try:
                init_resp = requests.post(init_url, params=init_params, headers=init_headers, timeout=15)
                if not init_resp.ok:
                    template.delete()
                    err_msg = init_resp.json().get("error", {}).get("message", "Unknown Meta error on upload init")
                    return Response({"error": f"Failed to initialize upload: {err_msg}"}, status=400)
                
                session_id = init_resp.json().get("id")
                
                # Step 2: Upload file data
                upload_url = f"{META_GRAPH_URL}/{session_id}"
                upload_headers = {
                    "Authorization": f"OAuth {token}",
                    "file_offset": "0",
                }
                upload_resp = requests.post(upload_url, headers=upload_headers, data=example_media.read(), timeout=30)
                
                if not upload_resp.ok:
                    template.delete()
                    err_msg = upload_resp.json().get("error", {}).get("message", "Unknown Meta error on upload")
                    return Response({"error": f"Failed to upload media: {err_msg}"}, status=400)
                    
                header_handle = upload_resp.json().get("h")
                
                # Inject example into components
                for comp in components:
                    if comp.get("type") == "HEADER" and comp.get("format") == header_type:
                        comp["example"] = {"header_handle": [header_handle]}
                        break
                        
            except requests.RequestException as exc:
                template.delete()
                return Response({"error": f"Meta Upload API call failed: {exc}"}, status=502)

        meta_payload = {
            "name":       name,
            "language":   language,
            "category":   category,
            "components": components,
        }

        meta_url = f"{META_GRAPH_URL}/{waba.waba_id}/message_templates"
        token = getattr(waba, "access_token", None)
        if not token:
            template.delete()
            return Response({"error": "No WhatsApp access token found for your organization. Please reconnect via Embedded Signup."}, status=400)
        headers  = {
            "Authorization": f"Bearer {token}",
            "Content-Type":  "application/json",
        }

        try:
            meta_resp = requests.post(meta_url, json=meta_payload, headers=headers, timeout=15)
            meta_data = meta_resp.json()
        except requests.RequestException as exc:
            # Save locally but flag Meta call failed
            template.status = "PENDING"
            template.save()
            return Response({
                "id":      template.id,
                "warning": f"Template saved locally but Meta submission failed: {exc}",
                "status":  "PENDING",
            }, status=202)

        if meta_resp.ok:
            template.template_id = meta_data.get("id", "")
            # Meta sometimes returns status directly
            meta_status = meta_data.get("status", "PENDING").upper()
            template.status = meta_status if meta_status in ("APPROVED", "PENDING", "REJECTED") else "PENDING"
            template.save()

            return Response({
                "id":          template.id,
                "template_id": template.template_id,
                "name":        template.name,
                "status":      template.status,
                "message":     "Template submitted to Meta for review.",
            }, status=201)
        else:
            # Meta rejected the submission
            err_dict = meta_data.get("error", {})
            error_msg = err_dict.get("error_user_msg") or err_dict.get("message", "Meta API error")
            err_data_detail = err_dict.get("error_data", {}).get("details")
            if err_data_detail:
                error_msg = f"{error_msg}: {err_data_detail}"
            print(f"❌ [META TEMPLATE ERROR] {meta_data}")
            template.status = "REJECTED"
            template.save()
            return Response({
                "id":          template.id,
                "error":       error_msg,
                "meta_error":  err_dict,
                "status":      "REJECTED",
            }, status=400)


class TemplateDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _get_template(self, request, pk):
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return None, None, None, err
        template = get_object_or_404(Template, pk=pk, organization=org)
        return org, waba, template, None


    # ── PATCH /api/templates/<id>/ ───────────────────────────────────────────
    def patch(self, request, pk):
        org, waba, template, err = self._get_template(request, pk)
        if err:
            return Response(err, status=400)

        editable = [
            "header_type", "header_text", "body_text",
            "footer_text", "buttons", "variables_count", "is_active",
        ]

        import json
        raw_buttons = request.data.get("buttons")
        if isinstance(raw_buttons, str):
            try:
                request.data["buttons"] = json.loads(raw_buttons)
            except json.JSONDecodeError:
                pass

        for field in editable:
            if field in request.data:
                setattr(template, field, request.data[field])

        # If header_type changed to a media format, ensure header_text is cleared
        if template.header_type in ("IMAGE", "VIDEO", "DOCUMENT") and "header_text" not in request.data:
            template.header_text = ""

        # If it's already synced to Meta, push the edit
        if template.template_id and waba:
            # Build components from updated template fields
            # We construct a dict simulating request.data for the builder
            comp_data = {
                "category":    template.category,
                "header_type": template.header_type,
                "header_text": template.header_text,
                "body_text":   template.body_text,
                "footer_text": template.footer_text,
                "buttons":     template.buttons,
            }
            components = _build_meta_components(comp_data)

            import os
            token = getattr(waba, "access_token", None)
            if not token:
                return Response({"error": "No WhatsApp access token found for your organization. Please reconnect via Embedded Signup."}, status=400)

            # Handle media upload for header (IMAGE, VIDEO, DOCUMENT)
            example_media = request.FILES.get("example_media")
            header_type = (template.header_type or "").upper()

            if example_media and header_type in ("IMAGE", "VIDEO", "DOCUMENT"):
                app_id = os.environ.get("META_APP_ID")
                if not app_id:
                    return Response({"error": "META_APP_ID is missing in server config."}, status=500)

                # Step 1: Initialize session
                init_url = f"{META_GRAPH_URL}/{app_id}/uploads"
                init_params = {
                    "file_length": example_media.size,
                    "file_type": example_media.content_type,
                }
                init_headers = {"Authorization": f"Bearer {token}"}

                try:
                    init_resp = requests.post(init_url, params=init_params, headers=init_headers, timeout=15)
                    if not init_resp.ok:
                        err_msg = init_resp.json().get("error", {}).get("message", "Unknown Meta error on upload init")
                        return Response({"error": f"Failed to initialize upload: {err_msg}"}, status=400)

                    session_id = init_resp.json().get("id")

                    # Step 2: Upload file data
                    upload_url = f"{META_GRAPH_URL}/{session_id}"
                    upload_headers = {
                        "Authorization": f"OAuth {token}",
                        "file_offset": "0",
                    }
                    upload_resp = requests.post(upload_url, headers=upload_headers, data=example_media.read(), timeout=30)

                    if not upload_resp.ok:
                        err_msg = upload_resp.json().get("error", {}).get("message", "Unknown Meta error on upload")
                        return Response({"error": f"Failed to upload media: {err_msg}"}, status=400)

                    header_handle = upload_resp.json().get("h")

                    # Inject example into components
                    for comp in components:
                        if comp.get("type") == "HEADER" and comp.get("format") == header_type:
                            comp["example"] = {"header_handle": [header_handle]}
                            break

                except requests.RequestException as exc:
                    return Response({"error": f"Meta Upload API call failed: {exc}"}, status=502)

            meta_url = f"{META_GRAPH_URL}/{template.template_id}"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type":  "application/json",
            }
            meta_payload = {
                "components": components,
            }

            try:
                resp = requests.post(meta_url, json=meta_payload, headers=headers, timeout=15)
                if not resp.ok:
                    err_json = resp.json().get("error", {})
                    meta_error = err_json.get("error_user_msg") or err_json.get("message", "Unknown Meta error")
                    err_details = err_json.get("error_data", {}).get("details")
                    if err_details:
                        meta_error = f"{meta_error} ({err_details})"
                    print(f"❌ [META TEMPLATE EDIT ERROR] {resp.status_code} - {resp.json()}")
                    return Response({"error": f"Failed to update on Meta: {meta_error}", "meta_error": err_json}, status=400)
                
                # Edit successful, Meta puts it back in PENDING
                template.status = "PENDING"
            except requests.RequestException as exc:
                return Response({"error": f"Meta API call failed: {exc}"}, status=502)

        template.save()

        return Response({
            "id":              template.id,
            "name":            template.name,
            "template_id":     template.template_id,
            "category":        template.category,
            "language":        template.language,
            "status":          template.status,
            "header_type":     template.header_type,
            "header_text":     template.header_text,
            "body_text":       template.body_text,
            "footer_text":     template.footer_text,
            "buttons":         template.buttons,
            "variables_count": template.variables_count,
            "is_active":       template.is_active,
        })

    # ── DELETE /api/templates/<id>/ ──────────────────────────────────────────
    def delete(self, request, pk):
        org, waba, template, err = self._get_template(request, pk)
        if err:
            return Response(err, status=400)

        meta_deleted = False
        meta_error = None

        # Delete from Meta if we have a template_id and waba
        if template.template_id and waba:
            try:
                import os
                token = getattr(waba, "access_token", None)
                if not token:
                    return Response({"error": "No WhatsApp access token found for your organization. Please reconnect via Embedded Signup."}, status=400)
                meta_url = f"{META_GRAPH_URL}/{waba.waba_id}/message_templates"
                headers  = {"Authorization": f"Bearer {token}"}
                params   = {"name": template.name}
                resp = requests.delete(meta_url, headers=headers, params=params, timeout=15)
                meta_deleted = resp.ok
                if not resp.ok:
                    meta_error = resp.json().get("error", {}).get("message", "Unknown Meta error")
            except requests.RequestException as exc:
                meta_error = str(exc)

        template.delete()

        return Response({
            "message":      "Template deleted from CRM.",
            "meta_deleted": meta_deleted,
            "meta_error":   meta_error,
        }, status=200)


class TemplateSyncView(APIView):
    """
    POST /api/templates/<id>/sync/
    Pull the latest status for a single template from Meta.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        org = getattr(request.user, "organization", None)
        if not org and hasattr(request.user, "membership"):
            org = request.user.membership.organization
        if not org:
            return Response({"error": "No organisation found."}, status=400)

        template = get_object_or_404(Template, pk=pk, organization=org)

        try:
            waba = org.waba_account
        except WABAAccount.DoesNotExist:
            return Response({"error": "WABA not connected."}, status=400)

        if not template.template_id:
            return Response({"error": "Template has no Meta ID yet (submission may have failed)."}, status=400)

        # Fetch from Meta
        meta_url = f"{META_GRAPH_URL}/{template.template_id}"
        headers  = {"Authorization": f"Bearer {waba.access_token}"}
        try:
            resp = requests.get(meta_url, headers=headers, timeout=15)
            data = resp.json()
        except requests.RequestException as exc:
            return Response({"error": f"Meta API call failed: {exc}"}, status=502)

        if resp.ok:
            new_status = data.get("status", template.status).upper()
            template.status = new_status
            
            meta_components = data.get("components", [])
            for comp in meta_components:
                comp_type = comp.get("type")
                if comp_type == "BODY":
                    template.body_text = comp.get("text", "")
                elif comp_type == "HEADER":
                    template.header_type = comp.get("format", "")
                    if template.header_type == "TEXT":
                        template.header_text = comp.get("text", "")
                elif comp_type == "FOOTER":
                    template.footer_text = comp.get("text", "")
                elif comp_type == "BUTTONS":
                    template.buttons = comp.get("buttons", [])

            import re
            template.variables_count = len(re.findall(r"\{\{\d+\}\}", template.body_text))
            
            template.save()
            return Response({
                "id":     template.id,
                "status": template.status,
                "synced": True,
            })
        else:
            err_msg = data.get("error", {}).get("message", "Unknown Meta error")
            return Response({"error": err_msg, "synced": False}, status=400)


class TemplateSyncAllView(APIView):
    """
    POST /api/templates/sync-all/
    List all templates for this WABA from Meta and update local statuses.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        org = getattr(request.user, "organization", None)
        if not org and hasattr(request.user, "membership"):
            org = request.user.membership.organization
        if not org:
            return Response({"error": "No organisation found."}, status=400)

        try:
            waba = org.waba_account
        except WABAAccount.DoesNotExist:
            return Response({"error": "WABA not connected."}, status=400)

        meta_url = f"{META_GRAPH_URL}/{waba.waba_id}/message_templates"
        
        token = getattr(waba, "access_token", None)
        if not token:
            return Response({"error": "No WhatsApp access token found for your organization. Please reconnect via Embedded Signup."}, status=400)
        headers  = {"Authorization": f"Bearer {token}"}
        params   = {"fields": "id,name,status,category,language,components", "limit": 250}

        meta_templates = []
        next_url = meta_url
        next_params = params
        max_pages = 50  # safety guard against infinite loops
        pages_fetched = 0

        while next_url and pages_fetched < max_pages:
            try:
                resp = requests.get(next_url, headers=headers, params=next_params, timeout=20)
                data = resp.json()
            except requests.RequestException as exc:
                return Response({"error": f"Meta API call failed: {exc}"}, status=502)

            if not resp.ok:
                return Response(
                    {"error": data.get("error", {}).get("message", "Meta API error")},
                    status=400,
                )

            meta_templates.extend(data.get("data", []))
            pages_fetched += 1
            next_url = data.get("paging", {}).get("next")
            next_params = None  # paging.next already contains query params

        updated = 0
        created = 0
        meta_template_ids = []

        for mt in meta_templates:
            meta_id     = mt.get("id")
            meta_status = mt.get("status", "").upper()
            meta_name   = mt.get("name", "")
            meta_cat    = mt.get("category", "UTILITY").upper()
            meta_lang   = mt.get("language", "en")
            
            # Extract components (body, header, footer, buttons)
            meta_components = mt.get("components", [])
            body_text = ""
            header_type = ""
            header_text = ""
            footer_text = ""
            buttons = []

            for comp in meta_components:
                comp_type = comp.get("type")
                if comp_type == "BODY":
                    body_text = comp.get("text", "")
                elif comp_type == "HEADER":
                    header_type = comp.get("format", "")
                    if header_type == "TEXT":
                        header_text = comp.get("text", "")
                elif comp_type == "FOOTER":
                    footer_text = comp.get("text", "")
                elif comp_type == "BUTTONS":
                    buttons = comp.get("buttons", [])

            import re
            variables_count = len(re.findall(r"\{\{\d+\}\}", body_text))

            if not meta_id or not meta_status:
                continue

            meta_template_ids.append(meta_id)

            rows = Template.objects.filter(organization=org, template_id=meta_id)
            if rows.exists():
                rows.update(
                    status=meta_status,
                    body_text=body_text,
                    variables_count=variables_count,
                    header_type=header_type,
                    header_text=header_text,
                    footer_text=footer_text,
                    buttons=buttons
                )
                updated += rows.count()
            else:
                # Template exists on Meta but not locally — create it
                Template.objects.create(
                    organization=org,
                    template_id=meta_id,
                    name=meta_name,
                    status=meta_status,
                    category=meta_cat if meta_cat in ("MARKETING", "UTILITY", "AUTHENTICATION") else "UTILITY",
                    language=meta_lang,
                    body_text=body_text,
                    variables_count=variables_count,
                    header_type=header_type,
                    header_text=header_text,
                    footer_text=footer_text,
                    buttons=buttons
                )
                created += 1

        # Delete local templates that are no longer in Meta
        deleted_count, _ = Template.objects.filter(organization=org).exclude(template_id__in=meta_template_ids).delete()

        return Response({
            "synced_from_meta": len(meta_templates),
            "updated_locally":  updated,
            "created_locally":  created,
            "deleted_locally":  deleted_count,
        })


class MetaCustomerListView(APIView):
    permission_classes = [permissions.IsAuthenticated]
 
    def get(self, request):
        user = request.user
 
        # ── Resolve org ───────────────────────────────────────────────────────
        org = getattr(user, "organization", None)
        if not org and hasattr(user, "membership"):
            org = user.membership.organization
        if not org and hasattr(user, "client_membership"):
            org = user.client_membership.client
 
        if not org:
            return Response({"detail": "No organization found."}, status=400)
 
        # ── Get WABA phone_number_id for this org ─────────────────────────────
        phone_number_id = None
        waba_phone = None
        if hasattr(org, "phone_number_id"):
            phone_number_id = org.phone_number_id
            waba_phone = org.phone_number
        else:
            try:
                waba = org.waba_account
                phone_number_id = waba.phone_number_id
                waba_phone = waba.phone_number
            except Exception:
                pass
 
        from django.db.models import Q, Count

        is_tp = _is_tech_provider(user)

        # ── Base queryset ─────────────────────────────────────────────────────
        if phone_number_id:
            qs = Conversation.objects.select_related("customer").filter(
                Q(client__phone_number_id=phone_number_id) | Q(phone_number_id=phone_number_id)
            )
        else:
            # Fallback: if no WABA connected yet, filter by org's clients
            qs = Conversation.objects.select_related("customer").filter(
                client__tech_provider=org
            )

        # Annotate non-campaign messages
        # ── Optional query filters ────────────────────────────────────────────
        number    = request.query_params.get("number",    "").strip()
        from_date = request.query_params.get("from_date", "").strip()
        to_date   = request.query_params.get("to_date",   "").strip()
        status    = request.query_params.get("status",    "").strip()
            
        qs = qs.annotate(
            last_msg_time=Max('messages__timestamp')
        ).order_by("-last_msg_time", "-created_at")
            
        if is_tp:
            qs = qs.annotate(
                closing_count=Count(
                    'messages',
                    filter=Q(messages__direction="inbound") & (
                        Q(messages__content__icontains="thank you") |
                        Q(messages__content__icontains="thanks") |
                        Q(messages__content__iexact="tq") |
                        Q(messages__content__iexact="thx")
                    ),
                    distinct=True
                )
            )
            
        qs = qs.order_by("-last_msg_time", "-created_at")

        # ── Optional query filters ────────────────────────────────────────────
        if number:
            qs = qs.filter(customer__phone__icontains=number)
        if from_date:
            qs = qs.filter(created_at__date__gte=from_date)
        if to_date:
            qs = qs.filter(created_at__date__lte=to_date)
        if status:
            if is_tp:
                # If status filter is passed for Tech Provider, we filter using the annotated closing_count
                if status in ["lead", "confirmed"]:
                    qs = qs.filter(closing_count__gt=0)
                elif status == "prospect":
                    qs = qs.filter(closing_count=0)
            else:
                qs = qs.filter(status=status)

        # ── Pagination ────────────────────────────────────────────────────────
        try:
            page_size = min(max(int(request.query_params.get("page_size", 20)), 1), 100)
        except (TypeError, ValueError):
            page_size = 20
        try:
            page_num = max(int(request.query_params.get("page", 1)), 1)
        except (TypeError, ValueError):
            page_num = 1
        paginator = Paginator(qs, page_size)
        page      = paginator.get_page(page_num)

        base_url = request.build_absolute_uri(request.path)

        def make_url(p):
            if p is None:
                return None
            params = request.query_params.copy()
            params["page"] = p
            return f"{base_url}?{params.urlencode()}"

        results = []
        for conv in page.object_list:
            cust = conv.customer
            phone = cust.phone
            if phone and len(phone) == 10 and phone.isdigit():
                phone = f"91{phone}"
                
            if is_tp:
                final_status = "confirmed" if conv.closing_count > 0 else "prospect"
            else:
                final_status = conv.status
                
            results.append({
                "conversation_id": conv.id,
                "customer_id":     cust.id,
                "name":            cust.name,
                "phone":           phone,
                "status":          final_status,
                "created_at":      conv.created_at.isoformat(),
            })
 
        return Response({
            "count":      paginator.count,
            "next":       make_url(page.next_page_number()     if page.has_next()     else None),
            "previous":   make_url(page.previous_page_number() if page.has_previous() else None),
            "results":    results,
            "page_size":  page_size,
            "waba_phone": waba_phone,
            "waba_id": phone_number_id,
        })

class MetaConversationMessageListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, conversation_id):
        user = request.user
        org = getattr(user, "organization", None)
        if not org and hasattr(user, "membership"):
            org = user.membership.organization
        if not org and hasattr(user, "client_membership"):
            org = user.client_membership.client

        if not org:
            return Response({"detail": "No organization found."}, status=400)

        try:
            conv = Conversation.objects.select_related("client", "customer").get(id=conversation_id)
        except Conversation.DoesNotExist:
            return Response({"error": "Conversation not found"}, status=404)

        # Basic security check
        phone_number_id = None
        if hasattr(org, "phone_number_id"):
            phone_number_id = org.phone_number_id
        else:
            try:
                phone_number_id = org.waba_account.phone_number_id
            except Exception:
                pass
            
        if phone_number_id:
            # Check client's phone_number_id first
            if conv.client and conv.client.phone_number_id == phone_number_id:
                pass # Authorized
            # Check conversation's own phone_number_id fallback
            elif conv.phone_number_id == phone_number_id:
                pass # Authorized
            # Check if tech provider
            elif conv.client and conv.client.tech_provider == org:
                pass # Authorized
            else:
                return Response({"error": "Unauthorized"}, status=403)

        conv_ids = [conv.id]
        try:
            if conv.customer and conv.customer.phone:
                digits = "".join(ch for ch in str(conv.customer.phone) if ch.isdigit())
                if len(digits) >= 10:
                    last10 = digits[-10:]
                    phone_variants = {
                        conv.customer.phone,
                        f"+91{last10}",
                        f"+{last10}",
                        f"91{last10}",
                        last10,
                    }
                    conv_pid = conv.phone_number_id or (conv.client.phone_number_id if conv.client else None)
                    if conv_pid or conv.client_id:
                        sibling_qs = Conversation.objects.filter(customer__phone__in=phone_variants)
                        if conv_pid:
                            sibling_qs = sibling_qs.filter(
                                Q(phone_number_id=conv_pid) | Q(client__phone_number_id=conv_pid)
                            )
                        else:
                            sibling_qs = sibling_qs.filter(client_id=conv.client_id)
                        matched_ids = list(sibling_qs.values_list("id", flat=True))
                        if matched_ids:
                            conv_ids = matched_ids
        except Exception as e:
            logger.warning("Failed to resolve sibling conversations for conv %s: %s", conv.id, e)
            conv_ids = [conv.id]

        msg_qs = Message.objects.filter(conversation_id__in=conv_ids).order_by("timestamp")
        messages = [
            {
                "id": m.id, 
                "user_msg": m.content if m.direction == "inbound" else None, 
                "bot_msg": m.content if m.direction == "outbound" else None,
                "user_timestamp": m.timestamp.isoformat() if m.direction == "inbound" else None, 
                "bot_timestamp": m.timestamp.isoformat() if m.direction == "outbound" else None,
                "status": m.status,
                "direction": m.direction,
                "message_type": m.message_type,
            }
            for m in msg_qs
        ]
        return Response({
            "conversationId": conv.id,
            "messages": messages,
        })

class MetaDirectMessageSendView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        org = getattr(user, "organization", None)
        if not org and hasattr(user, "membership"):
            org = user.membership.organization
        if not org and hasattr(user, "client_membership"):
            org = user.client_membership.client

        if not org:
            return Response({"detail": "No organization found."}, status=400)

        conversation_id = request.data.get("conversation_id")
        text = request.data.get("message")

        if not conversation_id or not text:
            return Response({"error": "conversation_id and message are required"}, status=400)

        try:
            conv = Conversation.objects.select_related("client", "customer").get(id=conversation_id)
        except Conversation.DoesNotExist:
            return Response({"error": "Conversation not found"}, status=404)

        waba = conv.client or org
        customer = conv.customer
        if not waba or not customer:
            return Response({"error": "Invalid conversation state"}, status=400)

        if hasattr(waba, "phone_number_id"):
            phone_number_id = waba.phone_number_id
        else:
            phone_number_id = getattr(waba.waba_account, "phone_number_id", None) if hasattr(waba, "waba_account") else None
            
        import os
        token = getattr(waba, "access_token", None) if hasattr(waba, "access_token") else None
        if not token and hasattr(waba, "waba_account"):
            token = getattr(waba.waba_account, "access_token", None)

        if not phone_number_id or not token:
            return Response({"error": "WABA not fully configured for this conversation."}, status=400)

        url = f"https://graph.facebook.com/v22.0/{phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
        payload = {
            "messaging_product": "whatsapp",
            "to": customer.phone,
            "type": "text",
            "text": {"body": text}
        }

        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=15)
            data = resp.json()
            if not resp.ok:
                error_msg = data.get("error", {}).get("message", "Unknown Meta error")
                return Response({"error": error_msg, "meta_response": data}, status=400)
            
            meta_message_id = data.get("messages", [{}])[0].get("id")

            # Pause Bot
            from CRM.models import ConversationState, Message
            try:
                state = ConversationState.objects.get(conversation=conv)
                state.stage = "human_handoff"
                state.save()
            except ConversationState.DoesNotExist:
                pass

            from CRM.models import ClientAccount
            msg_client = waba if isinstance(waba, ClientAccount) else None

            msg = Message.objects.create(
                conversation=conv,
                client=msg_client,
                customer=customer,
                content=text,
                direction='outbound',
                status='sent',
                message_type='text',
                meta_message_id=meta_message_id
            )

            return Response({
                "id": msg.id,
                "text": msg.content,
                "ts": msg.timestamp.timestamp() * 1000,
                "side": "bot",
                "status": msg.status,
                "type": msg.message_type
            })

        except requests.RequestException as exc:
            return Response({"error": f"Meta API call failed: {exc}"}, status=502)

class LeadsProspectsView(APIView):
    """
    GET /api/leads-prospects/
    
    Query params:
      - tab: 'leads' | 'prospects' | 'all' (default: 'all')
      - page: page number (default: 1)
      - page_size: items per page (default: 20)
      - search: filter by name or phone
    
    Returns customers with their chatbot state and collected fields.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        
        # ── Resolve org ───────────────────────────────────────────────────
        org = getattr(user, "organization", None)
        if not org and hasattr(user, "membership"):
            org = user.membership.organization
        
        if not org:
            return Response({"error": "No organization found."}, status=400)

        # ── Get WABA phone_number_id for filtering ────────────────────────
        phone_number_id = None
        try:
            waba = org.waba_account
            phone_number_id = waba.phone_number_id
        except Exception:
            pass

        # ── Query parameters ──────────────────────────────────────────────
        tab       = request.query_params.get("tab", "all")        # leads/prospects/all
        search    = request.query_params.get("search", "").strip()
        page_num  = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", 20))

        # ── Base queryset: Customers with conversations ───────────────────
        if phone_number_id:
            # Filter by org's WABA or directly by conversation's phone_number_id
            customers = Customer.objects.filter(
                (Q(conversations__client__phone_number_id=phone_number_id) |
                Q(conversations__phone_number_id=phone_number_id)),
                messages__direction="inbound"
            ).distinct()
        else:
            # Fallback: filter by org's clients
            customers = Customer.objects.filter(
                messages__direction="inbound",
                conversations__client__tech_provider=org
            ).distinct()

        # ── Search filter ─────────────────────────────────────────────────
        if search:
            customers = customers.filter(
                Q(name__icontains=search) | Q(phone__icontains=search)
            )

        # ── Tab filtering & Global Counts ─────────────────────────────────
        from CRM.models import WhatsAppSession
        # A phone is considered a "ticket lead" if they have a non-empty ticket_id
        raw_ticket_phones = WhatsAppSession.objects.exclude(ticket_id="").values_list("mobile_number", flat=True)
        ticket_phones_10d = set(p[-10:] for p in raw_ticket_phones if p)
        
        ticket_customer_ids = []
        for c_id, c_phone in customers.values_list('id', 'phone'):
            c_phone_10 = c_phone[-10:] if c_phone else ""
            if c_phone_10 in ticket_phones_10d:
                ticket_customer_ids.append(c_id)

        completed_conv_ids = ConversationState.objects.filter(
            organization=org,
            is_complete=True
        ).values_list("conversation_id", flat=True)

        leads_qs = customers.filter(
            Q(conversations__id__in=completed_conv_ids) | Q(id__in=ticket_customer_ids) | Q(conversations__status="confirmed")
        ).distinct()

        prospects_qs = customers.exclude(
            Q(conversations__id__in=completed_conv_ids) | Q(id__in=ticket_customer_ids) | Q(conversations__status="confirmed")
        ).distinct()

        total_count = customers.count()
        lead_count = leads_qs.count()
        prospect_count = prospects_qs.count()

        if tab in ["leads", "lead"]:
            customers = leads_qs
        elif tab in ["prospects", "prospect"]:
            customers = prospects_qs

        # ── Order by latest conversation ──────────────────────────────────
        customers = customers.order_by("-conversations__created_at")

        # ── Pagination ────────────────────────────────────────────────────
        paginator = Paginator(customers, page_size)
        page = paginator.get_page(page_num)

        # ── Build response ────────────────────────────────────────────────
        results = []
        for customer in page.object_list:
            # Get latest conversation for this specific org/WABA
            conv_qs = customer.conversations.all()
            if phone_number_id:
                conv_qs = conv_qs.filter(
                    Q(client__phone_number_id=phone_number_id) | Q(phone_number_id=phone_number_id)
                )
            else:
                conv_qs = conv_qs.filter(client__tech_provider=org)
                
            conv = conv_qs.order_by("-created_at").first()
            
            # Get chatbot state if exists
            state = None
            collected_fields = {}
            chatbot_stage = None
            is_complete = False
            
            if conv:
                try:
                    state = conv.chatbot_state
                    collected_fields = state.collected_fields
                    chatbot_stage = state.stage
                    is_complete = state.is_complete
                except ConversationState.DoesNotExist:
                    pass
            
            # Check if this customer has a ticket
            has_ticket = customer.id in ticket_customer_ids

            results.append({
                "id": customer.id,
                "name": customer.name,
                "phone": customer.phone,
                "status": "lead" if (is_complete or has_ticket or (conv and conv.status == "confirmed")) else "prospect",
                "chatbot_stage": chatbot_stage,
                "collected_fields": collected_fields,
                "message_count": state.message_count if state else 0,
                "last_chat": conv.created_at.isoformat() if conv else None,
                "conversation_id": conv.id if conv else None,
            })

        # ── Build pagination URLs ─────────────────────────────────────────
        base_url = request.build_absolute_uri(request.path)
        
        def make_url(p):
            if p is None:
                return None
            params = request.query_params.copy()
            params["page"] = p
            return f"{base_url}?{params.urlencode()}"

        return Response({
            "count": paginator.count,
            "total_count": total_count,
            "lead_count": lead_count,
            "prospect_count": prospect_count,
            "next": make_url(page.next_page_number() if page.has_next() else None),
            "previous": make_url(page.previous_page_number() if page.has_previous() else None),
            "results": results,
        })
    
META_GRAPH_BASE = "https://graph.facebook.com/v19.0"

# ─── Tech-provider guard ──────────────────────────────────────────────────────

TECH_PROVIDER_EMAILS = {"pranjalvejani2111@gmail.com"}
TECH_PROVIDER_DOMAIN = "@jmstech.co"


def _is_tech_provider(user) -> bool:
    email = (user.email or "").lower().strip()
    email_ok = (
        email in TECH_PROVIDER_EMAILS
        or email.endswith(TECH_PROVIDER_DOMAIN)
    )
    has_org = hasattr(user, "organization") and user.organization is not None
    return email_ok and has_org


def _get_tech_org(user):
    return user.organization if _is_tech_provider(user) else None


# ─── Live Meta fetch ──────────────────────────────────────────────────────────

def _meta_get(path: str, token: str, params: dict = None):
    """GET /{META_GRAPH_BASE}/{path}. Returns (data_dict, is_success)."""
    try:
        from CRM.META.meta_security import compute_appsecret_proof

        req_params = {"access_token": token, **(params or {})}
        proof = compute_appsecret_proof(token)
        if proof:
            req_params["appsecret_proof"] = proof
        resp = httpx.get(
            f"{META_GRAPH_BASE}/{path}",
            params=req_params,
            timeout=10,
        )
        return resp.json(), resp.is_success
    except Exception as exc:
        logger.warning("Meta GET /%s failed: %s", path, exc)
        return {}, False


def _fetch_waba_meta_status(client, tech_provider_token: str) -> dict:
    """
    Fetch live WABA + phone status from Meta for a ClientAccount.

    Priority:
      1. tech_provider_token  (permanent token fallback)
      2. client.access_token  (Embedded Signup token — fallback)

    Returns dict with meta_* keys that get merged into the client payload.
    These are exactly what TechProviderClients.jsx reads:
      meta_status, meta_waba_name, meta_account_review_status,
      meta_ban_state, meta_phone_number, meta_verified_name,
      meta_quality_rating, meta_phone_status, meta_error
    """
    waba_id         = client.waba_id
    phone_number_id = client.phone_number_id

    if not waba_id:
        return {"meta_status": "no_waba"}

    # 1. tech_provider_token  (permanent system token — always preferred to avoid expiry)
    # 2. client.access_token  (Embedded Signup token fallback)
    token = tech_provider_token or client.access_token
    if not token:
        return {"meta_status": "no_token"}

    # 1. Fetch WABA object
    waba_data, ok = _meta_get(
        waba_id,
        token,
        params={"fields": "id,name,account_review_status"},

    )

    if not ok:
        err = waba_data.get("error", {})
        return {
            "meta_status":      "error",
            "meta_error":       err.get("message", "Meta API error"),
            "meta_error_code":  err.get("code"),
        }

    result = {
        "meta_status":                "connected",
        "meta_waba_name":             waba_data.get("name"),
        "meta_account_review_status": waba_data.get("account_review_status"),  # APPROVED/PENDING/REJECTED
        "meta_ban_state":             None,               # NONE/SCHEDULE_FOR_DISABLE/DISABLE
    }

    # 2. Fetch phone number details
    if phone_number_id:
        phone_data, phone_ok = _meta_get(
            phone_number_id,
            token,
            params={"fields": "display_phone_number,verified_name,quality_rating,status"},
        )
        if phone_ok:
            result["meta_phone_number"]  = phone_data.get("display_phone_number")
            result["meta_verified_name"] = phone_data.get("verified_name")
            result["meta_quality_rating"]= phone_data.get("quality_rating")  # GREEN/YELLOW/RED
            result["meta_phone_status"]  = phone_data.get("status")          # CONNECTED/FLAGGED/RESTRICTED

    return result


# ─── Serialise helpers ────────────────────────────────────────────────────────

def _serialise_member(m):
    return {
        "id":        m.id,
        "full_name": m.full_name,
        "email":     m.user.email,
        "role":      m.role,
        "joined_at": m.created_at.isoformat(),
    }


def _get_active_campaigns_map():
    """
    Fetch all currently active (queued/running) campaigns in one query and
    index them by phone_number_id, waba_id, and organization email (lowercase).
    """
    by_phone = {}
    by_waba = {}
    by_email = {}

    try:
        active_qs = (
            Campaign.objects
            .filter(status__in=["queued", "running"])
            .select_related("organization", "organization__waba_account")
            .order_by("-created_at")
        )

        for campaign in active_qs:
            org = campaign.organization
            if not org:
                continue

            if org.email:
                email_key = org.email.strip().lower()
                if email_key not in by_email:
                    by_email[email_key] = campaign

            try:
                waba = org.waba_account
            except WABAAccount.DoesNotExist:
                waba = None

            if waba:
                if waba.phone_number_id and waba.phone_number_id not in by_phone:
                    by_phone[waba.phone_number_id] = campaign
                if waba.waba_id and waba.waba_id not in by_waba:
                    by_waba[waba.waba_id] = campaign
        # Also check Jaivik's dedicated campaign table (JaivikCampaignHistory)
        try:
            from .jaivik_views import JAIVIK_PHONE_NUMBER_ID
            jaivik_phone_id = str(JAIVIK_PHONE_NUMBER_ID or "1232951769906831").strip()
            if jaivik_phone_id and jaivik_phone_id not in by_phone:
                latest_pending = (
                    JaivikCampaignHistory.objects
                    .filter(status__iexact="Pending")
                    .exclude(campaign_run_id__isnull=True)
                    .exclude(campaign_run_id="")
                    .order_by("-sent_at")
                    .values("campaign_run_id")
                    .first()
                )
                if latest_pending:
                    run_id = latest_pending["campaign_run_id"]
                    counts = JaivikCampaignHistory.objects.filter(campaign_run_id=run_id).aggregate(
                        total_count=Count("id"),
                        sent_count=Count("id", filter=Q(status__iexact="Sent")),
                        failed_count=Count("id", filter=Q(status__iexact="Failed")),
                    )
                    sent_c = counts.get("sent_count") or 0
                    failed_c = counts.get("failed_count") or 0
                    total_c = counts.get("total_count") or 0
                    by_phone[jaivik_phone_id] = {
                        "id":           run_id,
                        "name":         "Jaivik Broadcast",
                        "status":       "running" if (sent_c > 0 or failed_c > 0) else "queued",
                        "sent_count":   sent_c,
                        "failed_count": failed_c,
                        "total_count":  total_c,
                    }
        except Exception as exc:
            logger.warning("Failed to fetch active Jaivik campaign for tech provider dashboard: %s", exc)
    except Exception as exc:
        logger.warning("Failed to fetch active campaigns for tech provider dashboard: %s", exc)

    return {"by_phone": by_phone, "by_waba": by_waba, "by_email": by_email}


def _match_active_campaign(client, active_map):
    """Resolve the active Campaign for a ClientAccount, if any."""
    if not active_map:
        return None
    if client.phone_number_id and client.phone_number_id in active_map["by_phone"]:
        return active_map["by_phone"][client.phone_number_id]
    if client.waba_id and client.waba_id in active_map["by_waba"]:
        return active_map["by_waba"][client.waba_id]
    if client.email:
        email_key = client.email.strip().lower()
        if email_key in active_map["by_email"]:
            return active_map["by_email"][email_key]
    return None


def _serialise_client(client, *, tech_provider_token: str, fetch_meta: bool = True, active_campaign=None):
    """
    Build full client payload for TechProviderClients.jsx.

    DB fields + live Meta fields merged together.
    TechProviderClients.jsx reads ALL of these directly off the client object.
    """
    members = [_serialise_member(m) for m in client.members.all()]

    active_campaign_data = None
    if active_campaign is not None:
        if isinstance(active_campaign, dict):
            active_campaign_data = active_campaign
        else:
            active_campaign_data = {
                "id":           active_campaign.id,
                "name":         active_campaign.name,
                "status":       active_campaign.status,
                "sent_count":   active_campaign.sent_count,
                "failed_count": active_campaign.failed_count,
                "total_count":  active_campaign.total_count,
            }

    payload = {
        # DB fields
        "id":                  client.id,
        "name":                client.name,
        "email":               client.email,
        "website":             client.website,
        "industry":            client.industry,
        "status":              client.status,           # CRM: pending/active/suspended
        "waba_connected":      client.waba_connected(),  # True if waba_id+phone_number_id+access_token
        "waba_id":             client.waba_id,
        "waba_name":           client.waba_name,
        "phone_number":        client.phone_number,
        "phone_number_id":     client.phone_number_id,
        "member_count":        len(members),
        "members":             members,
        "daily_messages":      getattr(client, 'daily_messages', 0),
        "weekly_messages":     getattr(client, 'weekly_messages', 0),
        "monthly_messages":    getattr(client, 'monthly_messages', 0),
        "total_messages":      getattr(client, 'total_messages', 0),
        "is_campaign_running": active_campaign_data is not None,
        "active_campaign":     active_campaign_data,
        "created_at":          client.created_at.isoformat(),
        "updated_at":          client.updated_at.isoformat(),
    }

    # Live Meta fields — merged in
    if fetch_meta and client.waba_id:
        meta = _fetch_waba_meta_status(client, tech_provider_token)
        payload.update(meta)
    else:
        payload["meta_status"] = "skipped"

    return payload


class TechProviderClientListView(APIView):
    """
    GET /api/techprovider/clients/

    Returns all ClientAccounts for this tech provider.
    Each client includes live WABA status from Meta Graph API.

    Query params (all optional):
      ?status=pending|active|suspended   — CRM filter
      ?search=<name or email>
      ?meta=0                            — skip live Meta fetch (faster, debug)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        org = _get_tech_org(request.user)
        if org is None:
            return Response(
                {"detail": "Access denied. Tech-provider credentials required."},
                status=status.HTTP_403_FORBIDDEN,
            )

        tech_token = getattr(settings, "META_PERMANENT_TOKEN", "") or ""

        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = today_start - timedelta(days=7)
        month_start = today_start - timedelta(days=30)

        qs = (
            org.clients
            .prefetch_related("members", "members__user")
            .annotate(
                total_messages=Count('messages', filter=Q(messages__direction='outbound')),
                daily_messages=Count('messages', filter=Q(messages__timestamp__gte=today_start, messages__direction='outbound')),
                weekly_messages=Count('messages', filter=Q(messages__timestamp__gte=week_start, messages__direction='outbound')),
                monthly_messages=Count('messages', filter=Q(messages__timestamp__gte=month_start, messages__direction='outbound'))
            )
            .order_by("-created_at")
        )

        status_filter = request.query_params.get("status", "").strip()
        search        = request.query_params.get("search", "").strip().lower()
        fetch_meta    = request.query_params.get("meta", "1") != "0"

        if status_filter:
            qs = qs.filter(status=status_filter)
        if search:
            qs = qs.filter(name__icontains=search) | qs.filter(email__icontains=search)

        active_campaigns_map = _get_active_campaigns_map()

        clients_data = [
            _serialise_client(
                c,
                tech_provider_token=tech_token,
                fetch_meta=fetch_meta,
                active_campaign=_match_active_campaign(c, active_campaigns_map),
            )
            for c in qs
        ]

        all_clients = org.clients.all()
        summary = {
            "total":             all_clients.count(),
            "active":            all_clients.filter(status="active").count(),
            "pending":           all_clients.filter(status="pending").count(),
            "suspended":         all_clients.filter(status="suspended").count(),
            "running_campaigns": sum(1 for c in clients_data if c.get("is_campaign_running")),
        }

        return Response({
            "tech_provider": org.name,
            "summary":       summary,
            "count":         len(clients_data),
            "clients":       clients_data,
        })


class TechProviderClientDetailView(APIView):
    """
    GET   /api/techprovider/clients/<pk>/   — full detail + live Meta status
    PATCH /api/techprovider/clients/<pk>/   — update CRM status
    """
    permission_classes = [IsAuthenticated]

    def _resolve(self, request, pk):
        org = _get_tech_org(request.user)
        if org is None:
            return None, None, None, Response(
                {"detail": "Access denied. Tech-provider credentials required."},
                status=status.HTTP_403_FORBIDDEN,
            )
        tech_token = getattr(settings, "META_PERMANENT_TOKEN", "") or ""

        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = today_start - timedelta(days=7)
        month_start = today_start - timedelta(days=30)

        try:
            client = (
                org.clients
                .prefetch_related("members", "members__user")
                .annotate(
                    total_messages=Count('messages', filter=Q(messages__direction='outbound')),
                    daily_messages=Count('messages', filter=Q(messages__timestamp__gte=today_start, messages__direction='outbound')),
                    weekly_messages=Count('messages', filter=Q(messages__timestamp__gte=week_start, messages__direction='outbound')),
                    monthly_messages=Count('messages', filter=Q(messages__timestamp__gte=month_start, messages__direction='outbound'))
                )
                .get(pk=pk)
            )
            return org, tech_token, client, None
        except ClientAccount.DoesNotExist:
            return None, None, None, Response(
                {"detail": "Client not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

    def get(self, request, pk):
        org, tech_token, client, err = self._resolve(request, pk)
        if err:
            return err

        active_campaigns_map = _get_active_campaigns_map()
        data = _serialise_client(
            client,
            tech_provider_token=tech_token,
            fetch_meta=True,
            active_campaign=_match_active_campaign(client, active_campaigns_map),
        )
        # Extra fields only in detail view
        data["phone_number_id"] = client.phone_number_id
        data["business_id"]     = client.business_id
        return Response(data)

    def patch(self, request, pk):
        """Update CRM status. Body: { "status": "active" }"""
        org, tech_token, client, err = self._resolve(request, pk)
        if err:
            return err

        new_status = request.data.get("status", "").strip()
        valid = {s[0] for s in ClientAccount.STATUS_CHOICES}
        if not new_status or new_status not in valid:
            return Response(
                {"detail": f"Invalid status. Choose from: {', '.join(sorted(valid))}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        client.status = new_status
        client.save(update_fields=["status", "updated_at"])
        return Response({
            "id":      client.id,
            "status":  client.status,
            "message": "Client status updated successfully.",
        })

class ClientMetaRegistrationView(APIView):
    permission_classes = [IsAuthenticated]

    def get_client(self, request):
        if hasattr(request.user, "client_membership"):
            return request.user.client_membership.client
            
        # If the user is a tech provider, they might be testing or setting up their own WABA.
        # Let's resolve their organization and treat them as their own client.
        org = None
        if hasattr(request.user, "organization") and request.user.organization:
            org = request.user.organization
        elif hasattr(request.user, "membership") and request.user.membership:
            org = request.user.membership.organization
            
        if org:
            # Get or create a "Self" client account for the tech provider
            email = org.email or request.user.email
            try:
                client = ClientAccount.objects.get(email=email)
                # Ensure it belongs to this tech provider (optional, but good for data integrity)
                if client.tech_provider_id != org.id:
                    client.tech_provider = org
                    client.save(update_fields=['tech_provider'])
            except ClientAccount.DoesNotExist:
                client = ClientAccount.objects.create(
                    tech_provider=org,
                    email=email,
                    name=f"{org.name} (Self)",
                    status="active",
                    website=org.website
                )
            return client
            
        return None

    def get(self, request):
        client = self.get_client(request)
        if not client:
            return Response({"error": "User is not associated with a client account."}, status=403)
        
        obj, created = MetaRegistrationDetails.objects.get_or_create(client=client)
        serializer = MetaRegistrationSerializer(obj)
        return Response(serializer.data)

    def put(self, request):
        client = self.get_client(request)
        if not client:
            return Response({"error": "User is not associated with a client account."}, status=403)
            
        obj, created = MetaRegistrationDetails.objects.get_or_create(client=client)
        
        # Update using partial=True and support for form-data
        serializer = MetaRegistrationSerializer(obj, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=400)


class TechProviderMetaRegistrationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        org = _get_tech_org(request.user)
        if not org:
            return Response({"error": "Access denied. Tech-provider credentials required."}, status=403)
            
        try:
            client = org.clients.get(pk=pk)
        except ClientAccount.DoesNotExist:
            return Response({"error": "Client not found."}, status=404)
            
        obj, created = MetaRegistrationDetails.objects.get_or_create(client=client)
        serializer = MetaRegistrationSerializer(obj)
        return Response(serializer.data)

class TechProviderMetaRegistrationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        org = _get_tech_org(request.user)
        if not org:
            return Response({"error": "Access denied. Tech-provider credentials required."}, status=403)
            
        try:
            client = org.clients.get(pk=pk)
        except ClientAccount.DoesNotExist:
            return Response({"error": "Client not found."}, status=404)
            
        obj, created = MetaRegistrationDetails.objects.get_or_create(client=client)
        serializer = MetaRegistrationSerializer(obj)
        return Response(serializer.data)


from django.shortcuts import render, redirect
from django.contrib import messages
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse

class TechProviderAuditLogListView(APIView):
    """
    GET /api/techprovider/audit-logs/
    GET /api/techprovider/clients/<pk>/audit-logs/

    Returns client-wise audit logs for the authenticated Tech Provider.
    Query params:
      - client_id: filter by specific ClientAccount id (or 'unassigned' for logs without a client)
      - category:  auth | client | waba | template | campaign | message | webhook | api
      - action:    substring match on action
      - search:    search across actor_email, path, action, client name
      - date_from: YYYY-MM-DD
      - date_to:   YYYY-MM-DD
      - group_by:  'client' to return logs grouped client-wise
      - page / page_size (default 50, max 200)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None):
        org = _get_tech_org(request.user)
        if not org:
            return Response({"error": "Tech provider access required"}, status=403)

        from CRM.models import AuditLog, ClientAccount, ClientMember
        from django.db.models import Count, Q
        from django.utils.dateparse import parse_date

        try:
            qs = (
                AuditLog.objects
                .select_related("client", "tech_provider", "actor")
                .all()
            )

            # Client filter (path pk takes priority over query param)
            client_id = pk if pk is not None else request.query_params.get("client_id")
            if client_id is not None and str(client_id).strip().lower() not in ("", "all"):
                client_id_str = str(client_id).strip()
                if client_id_str.lower() == "unassigned":
                    qs = qs.filter(client__isnull=True)
                elif client_id_str.isdigit():
                    cid = int(client_id_str)
                    # Enforce tenant isolation: client must belong to this tech provider
                    client_obj = ClientAccount.objects.filter(pk=cid, tech_provider=org).first()
                    if not client_obj:
                        return Response({"error": "Client not found"}, status=404)

                    related_q = Q(pk=cid)
                    if client_obj.email:
                        related_q |= Q(email__iexact=client_obj.email.strip())
                    if client_obj.waba_id:
                        related_q |= Q(waba_id=client_obj.waba_id.strip())
                    if client_obj.phone_number_id:
                        related_q |= Q(phone_number_id=client_obj.phone_number_id.strip())

                    related_clients = list(
                        ClientAccount.objects.filter(tech_provider=org)
                        .filter(related_q)
                        .values("id", "name", "email")
                    )
                    related_ids = [c["id"] for c in related_clients]
                    related_names = {c["name"].strip() for c in related_clients if c["name"]}
                    related_emails = {c["email"].strip() for c in related_clients if c["email"]}

                    member_emails = (
                        ClientMember.objects.filter(client_id__in=related_ids)
                        .exclude(user__email="")
                        .values_list("user__email", flat=True)
                    )
                    for em in member_emails:
                        if em and em.strip():
                            related_emails.add(em.strip())

                    # Enforce client isolation: never include logs explicitly tagged to another client
                    client_filter = Q(client_id__in=related_ids)
                    for email in related_emails:
                        client_filter |= (Q(client__isnull=True) & Q(actor_email__iexact=email))
                    for name in related_names:
                        client_filter |= (Q(client__isnull=True) & Q(tech_provider__name__iexact=name))

                    qs = qs.filter(client_filter)
                else:
                    return Response({"error": "Invalid client_id"}, status=400)

            category = (request.query_params.get("category") or "").strip()
            if category:
                qs = qs.filter(category=category)

            action = (request.query_params.get("action") or "").strip()
            if action:
                qs = qs.filter(action__icontains=action)

            status_code_param = (request.query_params.get("status_code") or "").strip()
            if status_code_param:
                if not status_code_param.isdigit():
                    return Response({"error": "Invalid status_code"}, status=400)
                qs = qs.filter(status_code=int(status_code_param))

            search = (request.query_params.get("search") or "").strip()
            if search:
                search_q = (
                    Q(actor_email__icontains=search)
                    | Q(path__icontains=search)
                    | Q(action__icontains=search)
                    | Q(client__name__icontains=search)
                    | Q(tech_provider__name__icontains=search)
                    | Q(ip_address__icontains=search)
                    | Q(device__icontains=search)
                )
                if search.isdigit():
                    search_q |= Q(status_code=int(search))
                qs = qs.filter(search_q)

            date_from = (request.query_params.get("date_from") or "").strip()
            if date_from:
                parsed_from = parse_date(date_from)
                if not parsed_from:
                    return Response({"error": "Invalid date_from format. Use YYYY-MM-DD."}, status=400)
                qs = qs.filter(created_at__date__gte=parsed_from)

            date_to = (request.query_params.get("date_to") or "").strip()
            if date_to:
                parsed_to = parse_date(date_to)
                if not parsed_to:
                    return Response({"error": "Invalid date_to format. Use YYYY-MM-DD."}, status=400)
                qs = qs.filter(created_at__date__lte=parsed_to)

            # Client-wise summary counts for sidebar/filter dropdown
            # Merge duplicate client entries sharing the same email, waba_id, or phone_number_id
            client_summary_rows = (
                qs.values(
                    "client_id",
                    "client__name",
                    "client__phone_number_id",
                    "client__email",
                    "client__waba_id",
                )
                .annotate(log_count=Count("id"))
                .order_by("-log_count")
            )
            merged_clients = []
            key_to_idx = {}
            for row in client_summary_rows:
                cid_val = row["client_id"]
                if cid_val is None:
                    merged_clients.append({
                        "client_id": None,
                        "client_name": "TechProvider / Unassigned",
                        "phone_number_id": None,
                        "log_count": row["log_count"],
                    })
                    continue

                email_key = f"email:{row['client__email'].strip().lower()}" if row.get("client__email") else None
                waba_key = f"waba:{row['client__waba_id'].strip()}" if row.get("client__waba_id") else None
                phone_key = f"phone:{row['client__phone_number_id'].strip()}" if row.get("client__phone_number_id") else None
                keys = [k for k in (email_key, waba_key, phone_key) if k]

                existing_idx = None
                for k in keys:
                    if k in key_to_idx:
                        existing_idx = key_to_idx[k]
                        break

                if existing_idx is not None:
                    merged_clients[existing_idx]["log_count"] += row["log_count"]
                    if not merged_clients[existing_idx]["phone_number_id"] and row["client__phone_number_id"]:
                        merged_clients[existing_idx]["phone_number_id"] = row["client__phone_number_id"]
                    for k in keys:
                        key_to_idx[k] = existing_idx
                else:
                    idx = len(merged_clients)
                    merged_clients.append({
                        "client_id": cid_val,
                        "client_name": row["client__name"] or "TechProvider / Unassigned",
                        "phone_number_id": row["client__phone_number_id"],
                        "log_count": row["log_count"],
                    })
                    for k in keys:
                        key_to_idx[k] = idx

            clients_summary = sorted(merged_clients, key=lambda x: x["log_count"], reverse=True)

            total_count = qs.count()
            try:
                page = max(1, int(request.query_params.get("page", 1)))
            except (TypeError, ValueError):
                page = 1
            try:
                page_size = min(200, max(1, int(request.query_params.get("page_size", 50))))
            except (TypeError, ValueError):
                page_size = 50

            offset = (page - 1) * page_size
            logs = qs[offset : offset + page_size]

            def _serialize(log):
                display_name = (
                    log.client.name
                    if log.client
                    else (log.tech_provider.name if log.tech_provider else "TechProvider / Unassigned")
                )
                return {
                    "id": log.id,
                    "client_id": log.client_id,
                    "client_name": display_name,
                    "client_phone_number_id": log.client.phone_number_id if log.client else None,
                    "organization_id": log.tech_provider_id,
                    "organization_name": log.tech_provider.name if log.tech_provider else None,
                    "actor_id": log.actor_id,
                    "actor_email": log.actor_email,
                    "action": log.action,
                    "category": log.category,
                    "method": log.method,
                    "path": log.path,
                    "status_code": log.status_code,
                    "ip_address": log.ip_address,
                    "device": log.device,
                    "user_agent": log.user_agent,
                    "metadata": log.metadata,
                    "created_at": log.created_at.isoformat() if log.created_at else None,
                }

            serialized = [_serialize(log) for log in logs]

            if (request.query_params.get("group_by") or "").strip().lower() == "client":
                grouped = {}
                for item in serialized:
                    key = str(item["client_id"]) if item["client_id"] is not None else "unassigned"
                    if key not in grouped:
                        grouped[key] = {
                            "client_id": item["client_id"],
                            "client_name": item["client_name"],
                            "client_phone_number_id": item["client_phone_number_id"],
                            "logs": [],
                        }
                    grouped[key]["logs"].append(item)
                return Response({
                    "count": total_count,
                    "page": page,
                    "page_size": page_size,
                    "clients_summary": clients_summary,
                    "grouped_by_client": list(grouped.values()),
                })

            return Response({
                "count": total_count,
                "page": page,
                "page_size": page_size,
                "clients_summary": clients_summary,
                "results": serialized,
            })
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Error fetching tech provider audit logs")
            return Response({"error": "Failed to fetch audit logs"}, status=500)


def _authenticate_client(request):
    auth_header = request.headers.get("Authorization", "")
    phone_number_id = None
    if auth_header.startswith("Bearer "):
        phone_number_id = auth_header.replace("Bearer ", "").strip()
    if not phone_number_id:
        return None, JsonResponse({"error": "phone_number_id is required in Authorization header"}, status=401)
    if phone_number_id not in ["1160424227149252", "1232951769906831"]:
        return None, JsonResponse({"error": "Unauthorized phone_number_id. Only JMS is allowed."}, status=403)
        
    return phone_number_id, None

def _strict_jaivik_auth(request):
    auth_header = request.headers.get("Authorization", "")
    phone_number_id = None
    if auth_header.startswith("Bearer "):
        phone_number_id = auth_header.replace("Bearer ", "").strip()
    
    if not phone_number_id:
        phone_number_id = request.GET.get("auth") or request.POST.get("auth")
        
    if phone_number_id != "1232951769906831":
        return JsonResponse({"error": "Unauthorized access. Invalid or missing auth."}, status=403)
        
    return None

@csrf_exempt
def jaivik_template_view(request):
    """Admin view to upload and configure Jaivik dynamic templates."""
    from .models import JaivikTemplate, JaivikContact
    import os, base64

    font_b64 = {}
    for fname in ['framdcn.ttf', 'calibri.ttf', 'msuighur.ttf', 'SitkaVF.ttf', 'sylfaen.ttf']:
        fpath = os.path.join(settings.BASE_DIR, 'CRM', 'fonts', fname)
        if os.path.exists(fpath):
            with open(fpath, 'rb') as ff:
                font_b64[fname.split('.')[0]] = base64.b64encode(ff.read()).decode('ascii')
    
    is_api = request.headers.get("Authorization", "").startswith("Bearer ")
    
    # Allow browser to load HTML directly without auth
    if request.method == "GET" and not is_api:
        active_template = JaivikTemplate.objects.filter(is_active=True).first()
        # if active_template:
        #     print(f"[JAIVIK GET TEMPLATE] ID={active_template.id} | name_font={active_template.name_font} | address_font={active_template.address_font} | phone_font={active_template.phone_font} | sizes=({active_template.font_size}, {active_template.address_font_size}, {active_template.phone_font_size}) | pos=({active_template.name_x}, {active_template.name_y})", flush=True)
        # print(f"[JAIVIK GET TEMPLATE] Loaded embedded Base64 fonts: {list(font_b64.keys())}", flush=True)
        contact_list_id = (request.POST.get("contact_list_id") or request.GET.get("contact_list_id") or "").strip()
        if contact_list_id and contact_list_id.isdigit():
            contacts = JaivikContact.objects.filter(contact_list_id=int(contact_list_id))
        else:
            contacts = JaivikContact.objects.all().order_by('-id')
        contacts_count = contacts.count()
        # Provide the token to the template so forms can submit successfully
        return render(request, "jaivik_admin.html", {
            "active_template": active_template,
            "auth_token": "1232951769906831",
            "contacts": contacts[:200],
            "contacts_count": contacts_count,
            "font_b64": font_b64
        })
        
    auth_err = _strict_jaivik_auth(request)
    if auth_err: return auth_err

    
    if request.method == "POST":
        base_image = request.FILES.get("base_image")
        name_x = request.POST.get("name_x", 100)
        name_y = request.POST.get("name_y", 100)
        font_size = request.POST.get("font_size", 60)
        phone_font_size = request.POST.get("phone_font_size", 45)
        address_font_size = request.POST.get("address_font_size", 45)
        text_color = request.POST.get("text_color", "#000000")
        name_font = request.POST.get("name_font", "Montserrat-ExtraBold.ttf")
        address_font = request.POST.get("address_font", "Montserrat-Medium.ttf")
        phone_font = request.POST.get("phone_font", "Montserrat-SemiBold.ttf")
        
        active_template = JaivikTemplate.objects.filter(is_active=True).first()
        # print("\n" + "="*60, flush=True)
        # print(f"[JAIVIK TEMPLATE SAVE] POST DATA -> name_font={name_font}, address_font={address_font}, phone_font={phone_font}, size=({font_size}, {address_font_size}, {phone_font_size}), pos=({name_x}, {name_y})", flush=True)
        # print("="*60 + "\n", flush=True)
        
        if base_image:
            JaivikTemplate.objects.update(is_active=False)
            JaivikTemplate.objects.create(
                base_image=base_image,
                name_x=int(name_x),
                name_y=int(name_y),
                font_size=int(font_size),
                phone_font_size=int(phone_font_size),
                address_font_size=int(address_font_size),
                text_color=text_color,
                name_font=name_font,
                address_font=address_font,
                phone_font=phone_font,
                is_active=True
            )
            if is_api:
                return JsonResponse({"success": True, "message": "Template saved and activated successfully"})
            messages.success(request, "New template saved and activated successfully!")
        elif active_template:
            active_template.name_x = int(name_x)
            active_template.name_y = int(name_y)
            active_template.font_size = int(font_size)
            active_template.phone_font_size = int(phone_font_size)
            active_template.address_font_size = int(address_font_size)
            active_template.text_color = text_color
            active_template.name_font = name_font
            active_template.address_font = address_font
            active_template.phone_font = phone_font
            active_template.save()
            if is_api:
                return JsonResponse({"success": True, "message": "Active template updated successfully"})
            messages.success(request, "Active template updated successfully!")
        else:
            if is_api:
                return JsonResponse({"error": "Please upload a valid image."}, status=400)
            messages.error(request, "Please upload a valid image.")
            
        return redirect('jaivik-template-view')
            
    if is_api:
        return JsonResponse({"error": "Method not allowed"}, status=405)
        
    active_template = JaivikTemplate.objects.filter(is_active=True).first()
    contacts = JaivikContact.objects.all().order_by('-id')
    contacts_count = contacts.count()
    auth_token = request.GET.get("auth") or request.POST.get("auth") or "1232951769906831"
    return render(request, "jaivik_admin.html", {
        "active_template": active_template,
        "auth_token": auth_token,
        "contacts": contacts[:200],
        "contacts_count": contacts_count,
        "font_b64": font_b64
    })


@csrf_exempt
def jaivik_preview_view(request):
    """In-memory PIL preview API: returns exact image/jpeg without saving to DB or storage."""
    auth_err = _strict_jaivik_auth(request)
    if auth_err:
        return auth_err

    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    from django.http import HttpResponse
    from .models import JaivikTemplate
    from .jaivik_views import render_jaivik_image_bytes

    active_template = JaivikTemplate.objects.filter(is_active=True).first()
    uploaded_image = request.FILES.get("base_image")

    if not uploaded_image and (not active_template or not active_template.base_image):
        return JsonResponse({"error": "No base_image provided and no active template found."}, status=400)

    def _safe_int(val, default):
        try:
            return int(val)
        except (TypeError, ValueError):
            return int(default)

    name_x = _safe_int(request.POST.get("name_x"), active_template.name_x if active_template else 100)
    name_y = _safe_int(request.POST.get("name_y"), active_template.name_y if active_template else 100)
    font_size = _safe_int(request.POST.get("font_size"), active_template.font_size if active_template else 60)
    address_font_size = _safe_int(
        request.POST.get("address_font_size"),
        getattr(active_template, "address_font_size", 45) if active_template else 45,
    )
    phone_font_size = _safe_int(
        request.POST.get("phone_font_size"),
        getattr(active_template, "phone_font_size", 45) if active_template else 45,
    )
    text_color = (request.POST.get("text_color") or (active_template.text_color if active_template else "#000000")).strip()
    name_font = (request.POST.get("name_font") or (getattr(active_template, "name_font", "framdcn.ttf") if active_template else "framdcn.ttf")).strip()
    address_font = (request.POST.get("address_font") or (getattr(active_template, "address_font", "framdcn.ttf") if active_template else "framdcn.ttf")).strip()
    phone_font = (request.POST.get("phone_font") or (getattr(active_template, "phone_font", "framdcn.ttf") if active_template else "framdcn.ttf")).strip()

    sample_name = (request.POST.get("sample_name") or request.POST.get("name") or "Sample Name").strip()
    if "sample_address" in request.POST:
        sample_address = (request.POST.get("sample_address") or "").strip()
    elif "address" in request.POST:
        sample_address = (request.POST.get("address") or "").strip()
    else:
        sample_address = ""
    sample_phone = (request.POST.get("sample_phone") or request.POST.get("phone") or "9876543210").strip()
    text_only = str(request.POST.get("text_only", "")).strip().lower() == "true"

    try:
        if uploaded_image:
            img_bytes = render_jaivik_image_bytes(
                base_image_file=uploaded_image,
                name=sample_name,
                phone=sample_phone,
                address=sample_address,
                name_x=name_x,
                name_y=name_y,
                font_size=font_size,
                address_font_size=address_font_size,
                phone_font_size=phone_font_size,
                text_color=text_color,
                name_font=name_font,
                address_font=address_font,
                phone_font=phone_font,
                text_only=text_only,
            )
        else:
            with active_template.base_image.open("rb") as f:
                img_bytes = render_jaivik_image_bytes(
                    base_image_file=f,
                    name=sample_name,
                    phone=sample_phone,
                    address=sample_address,
                    name_x=name_x,
                    name_y=name_y,
                    font_size=font_size,
                    address_font_size=address_font_size,
                    phone_font_size=phone_font_size,
                    text_color=text_color,
                    name_font=name_font,
                    address_font=address_font,
                    phone_font=phone_font,
                    text_only=text_only,
                )
    except Exception as e:
        return JsonResponse({"error": f"Failed to render preview: {str(e)}"}, status=500)

    content_type = "image/png" if text_only else "image/jpeg"
    response = HttpResponse(img_bytes, content_type=content_type)
    response["Cache-Control"] = "no-store"
    return response


import csv
import io

@csrf_exempt
def jaivik_upload_csv_view(request):
    """Admin view to upload CSV and populate JaivikContact."""
    auth_err = _strict_jaivik_auth(request)
    if auth_err: return auth_err
    
    from .models import JaivikContact
    
    is_api = request.headers.get("Authorization", "").startswith("Bearer ")
        
    if request.method == "POST":
        csv_file = request.FILES.get("csv_file")
        if not csv_file:
            if is_api: return JsonResponse({"error": "Please upload a CSV file."}, status=400)
            messages.error(request, "Please upload a CSV file.")
            return redirect('jaivik-template-view')
        
        if not csv_file.name.endswith('.csv'):
            if is_api: return JsonResponse({"error": "File is not a valid CSV."}, status=400)
            messages.error(request, "File is not a valid CSV.")
            return redirect('jaivik-template-view')
            
        try:
            file_data = csv_file.read().decode("utf-8")
            csv_data = csv.reader(io.StringIO(file_data))
            
            # Clear old contacts so only the newly uploaded CSV is stored
            JaivikContact.objects.all().delete()
            
            # Read first row to see if it's a header
            first_row = next(csv_data, None)
            if first_row:
                if any(c.isalpha() for c in first_row[0]):
                    pass # Header skipped
                else:
                    _process_row(first_row, JaivikContact)
                    
            count = 0
            for row in csv_data:
                if _process_row(row, JaivikContact):
                    count += 1
                    
            if is_api:
                return JsonResponse({"success": True, "imported_count": count})
            messages.success(request, f"Successfully imported/updated {count} contacts from CSV!")
        except Exception as e:
            if is_api:
                return JsonResponse({"error": f"Error processing CSV: {str(e)}"}, status=500)
            messages.error(request, f"Error processing CSV: {str(e)}")
            
    if is_api:
        return JsonResponse({"error": "Method not allowed"}, status=405)
    return redirect('/jaivik-template/?step=contactsTab#contactsTab')

def _process_row(row, JaivikContact):
    if len(row) >= 2:
        phone = row[0].strip()
        name = row[1].strip()
        address = row[2].strip() if len(row) > 2 else ""
        if phone:
            clean_phone = phone.lstrip('+')
            obj, created = JaivikContact.objects.update_or_create(
                phone=clean_phone,
                defaults={'name': name, 'address': address}
            )
            return True
    return False


@csrf_exempt
def jaivik_campaign_view(request):
    """Admin view to trigger outbound template campaign."""
    auth_err = _strict_jaivik_auth(request)
    if auth_err: return auth_err
    
    from .models import JaivikContact, JaivikTemplate, JaivikCampaignHistory
    from .jaivik_views import generate_jaivik_image, jaivik_send_template
    import json
    
    is_api = request.headers.get("Authorization", "").startswith("Bearer ")
    
    if request.method == "POST":
        active_template = JaivikTemplate.objects.filter(is_active=True).first()
        # print("\n" + "="*60, flush=True)
        # print(f"[JAIVIK CAMPAIGN START] active_template={active_template.id if active_template else None} | fonts=({getattr(active_template, 'name_font', None)}, {getattr(active_template, 'address_font', None)}, {getattr(active_template, 'phone_font', None)})", flush=True)
        # print("="*60 + "\n", flush=True)
        
        # Support dynamic media type (image, video, document) with fixed hardcoded template names
        media_type = (request.POST.get("media_type") or "image").lower().strip()
        
        # Hardcode fixed Meta template names per type
        TEMPLATE_NAME_MAP = {
            "image": "image_",
            "video": "video_",
            "document": "document"
        }
        meta_template_name = TEMPLATE_NAME_MAP.get(media_type, "image_")
        meta_language_code = request.POST.get("language_code") or "en"
        media_url_input = request.POST.get("media_url", "").strip()
        doc_filename = request.POST.get("document_filename", "").strip()

        # Handle direct file upload (saved via default_storage to blob / media storage)
        uploaded_media_file = request.FILES.get("media_file")
        direct_media_url = ""
        if uploaded_media_file:
            from django.core.files.storage import default_storage
            import time
            ts = int(time.time())
            folder = f"jaivik/{media_type}s"
            saved_name = default_storage.save(f"{folder}/{ts}_{uploaded_media_file.name}", uploaded_media_file)
            f_url = default_storage.url(saved_name)
            if f_url.startswith('/'):
                domain = getattr(settings, "DOMAIN_URL", "https://whatsappcrmsaas-emdke9dnb4f8bne6.centralindia-01.azurewebsites.net").rstrip('/')
                direct_media_url = f"{domain}{f_url}"
            else:
                direct_media_url = f_url
            if not doc_filename:
                doc_filename = uploaded_media_file.name
        elif media_url_input:
            direct_media_url = media_url_input

        if media_type == "image" and not active_template and not direct_media_url:
            if is_api: return JsonResponse({"error": "No active template or image provided"}, status=404)
            messages.error(request, "No active template found!")
            return render(request, "jaivik_admin.html")
            
        import uuid
        run_id = str(uuid.uuid4())
            
        contact_list_id = (request.POST.get("contact_list_id") or request.GET.get("contact_list_id") or "").strip()
        if not contact_list_id or not contact_list_id.isdigit():
            err_msg = "contact_list_id is required to run a campaign. Please select a contact list and try again."
            if is_api:
                return JsonResponse({"error": err_msg}, status=400)
            messages.error(request, err_msg)
            return redirect('/jaivik-template/?step=campaignTab#campaignTab')

        contacts = JaivikContact.objects.filter(contact_list_id=int(contact_list_id))
        if not contacts.exists():
            err_msg = f"No contacts found for contact_list_id={contact_list_id}."
            if is_api:
                return JsonResponse({"error": err_msg}, status=400)
            messages.error(request, err_msg)
            return redirect('/jaivik-template/?step=campaignTab#campaignTab')
        count = 0
        errors = []
        import base64
        from .jaivik_views import JAIVIK_PHONE_NUMBER_ID
        from CRM.models import ClientAccount, WABAAccount

        # Enforce strict multi-tenant security: Jaivik must have its own DB access_token
        jaivik_phone_id = str(JAIVIK_PHONE_NUMBER_ID or "1232951769906831").strip()
        has_jaivik_token = (
            ClientAccount.objects.filter(phone_number_id=jaivik_phone_id)
            .exclude(access_token__isnull=True)
            .exclude(access_token="")
            .exists()
            or WABAAccount.objects.filter(phone_number_id=jaivik_phone_id)
            .exclude(access_token__isnull=True)
            .exclude(access_token="")
            .exists()
        )
        if not has_jaivik_token:
            err_msg = "No WhatsApp access token found for Jaivik account in database."
            if is_api:
                return JsonResponse({"error": err_msg}, status=400)
            messages.error(request, err_msg)
            return redirect('/jaivik-template/?step=campaignTab#campaignTab')

        conn_str = (
            os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
            or os.environ.get("DEPLOYMENT_STORAGE_CONNECTION_STRING")
            or ""
        ).strip()
        queue_name = (os.environ.get("AZURE_QUEUE_NAME") or "whatsapp-campaigns").strip()
        if not conn_str:
            err_msg = "Campaign queue is not configured (AZURE_STORAGE_CONNECTION_STRING missing)."
            if is_api:
                return JsonResponse({"error": err_msg}, status=500)
            messages.error(request, err_msg)
            return redirect('/jaivik-template/?step=campaignTab#campaignTab')

        # 1. Prepare components & create Pending history records
        prepared_entries = []
        for contact in contacts:
            try:
                if media_type == "video":
                    v_url = direct_media_url
                    if not v_url:
                        raise ValueError("No video file or URL provided for video campaign.")
                    header_component = {
                        "type": "header",
                        "parameters": [{"type": "video", "video": {"link": v_url}}]
                    }
                elif media_type == "document":
                    d_url = direct_media_url
                    if not d_url:
                        raise ValueError("No document file or URL provided for document campaign.")
                    doc_obj = {"link": d_url}
                    if doc_filename:
                        doc_obj["filename"] = doc_filename
                    header_component = {
                        "type": "header",
                        "parameters": [{"type": "document", "document": doc_obj}]
                    }
                else:
                    if direct_media_url:
                        img_url = direct_media_url
                    else:
                        img_url = generate_jaivik_image(contact, active_template)
                    header_component = {
                        "type": "header",
                        "parameters": [{"type": "image", "image": {"link": img_url}}]
                    }

                body_component = {
                    "type": "body",
                    "parameters": [{"type": "text", "text": (contact.name or "").strip() or "Customer"}]
                }
                components = [header_component, body_component]

                history_rec = JaivikCampaignHistory.objects.create(
                    contact=contact,
                    phone=contact.phone,
                    name=contact.name,
                    template=active_template,
                    campaign_run_id=run_id,
                    status="Pending",
                    error_message="",
                )
                prepared_entries.append({
                    "history_id": history_rec.id,
                    "phone": contact.phone,
                    "components": components,
                })
            except Exception as e:
                logger.warning("Error preparing Jaivik campaign contact %s: %s", contact.phone, e)
                JaivikCampaignHistory.objects.create(
                    contact=contact,
                    phone=contact.phone,
                    name=contact.name,
                    template=active_template,
                    campaign_run_id=run_id,
                    status="Failed",
                    error_message=str(e)[:500],
                )
                errors.append({"phone": contact.phone, "error": str(e)})

        if not prepared_entries:
            if is_api:
                return JsonResponse({"success": False, "campaign_run_id": run_id, "errors": errors}, status=400)
            messages.error(request, "Failed to prepare any contacts for the campaign.")
            return redirect('/jaivik-template/?step=analyticsTab#analyticsTab')

        # 2. Split into size-safe batches (max 50 recipients / 40 KB per message)
        max_batch_size = int(os.environ.get("AZURE_CAMPAIGN_BATCH_SIZE", "50"))
        max_payload_bytes = 40_000
        raw_batches = []
        current_batch = []
        base_size = 300
        current_size = base_size

        for entry in prepared_entries:
            entry_size = len(json.dumps(entry).encode("utf-8")) + 2
            if current_batch and (
                len(current_batch) >= max_batch_size
                or current_size + entry_size > max_payload_bytes
            ):
                raw_batches.append(current_batch)
                current_batch = []
                current_size = base_size
            current_batch.append(entry)
            current_size += entry_size
        if current_batch:
            raw_batches.append(current_batch)

        # 3. Push batches to Azure Storage Queue (NO access_token in payload)
        queued_batches = 0
        queued_history_ids = set()
        try:
            from azure.storage.queue import QueueClient

            queue_client = QueueClient.from_connection_string(conn_str, queue_name)
            total_batches = len(raw_batches)
            for idx, batch_recipients in enumerate(raw_batches, start=1):
                payload = {
                    "campaign_type": "jaivik",
                    "campaign_run_id": run_id,
                    "waba_phone_number_id": jaivik_phone_id,
                    "template_name": meta_template_name,
                    "language_code": meta_language_code,
                    "batch_index": idx,
                    "total_batches": total_batches,
                    "recipients": batch_recipients,
                }
                encoded_msg = base64.b64encode(
                    json.dumps(payload).encode("utf-8")
                ).decode("utf-8")
                queue_client.send_message(encoded_msg)
                queued_batches += 1
                for r in batch_recipients:
                    queued_history_ids.add(r["history_id"])
        except Exception as e:
            logger.exception("Failed to queue Jaivik campaign %s to Azure Storage Queue", run_id)
            unqueued_ids = [
                r["history_id"] for r in prepared_entries if r["history_id"] not in queued_history_ids
            ]
            if unqueued_ids:
                JaivikCampaignHistory.objects.filter(id__in=unqueued_ids).update(
                    status="Failed",
                    error_message=f"Queue Error: {str(e)[:500]}",
                )
            if is_api:
                return JsonResponse(
                    {
                        "success": False,
                        "error": f"Failed to queue Jaivik campaign: {str(e)}",
                        "campaign_run_id": run_id,
                        "batches_queued": queued_batches,
                    },
                    status=500,
                )
            messages.error(request, f"Failed to queue campaign: {str(e)}")
            return redirect('/jaivik-template/?step=analyticsTab#analyticsTab')

        count = len(queued_history_ids)
        if is_api:
            return JsonResponse(
                {
                    "success": True,
                    "campaign_run_id": run_id,
                    "queued_count": count,
                    "batches_queued": queued_batches,
                    "status": "queued",
                    "message": "Campaign launched! Messages are being sent in the background.",
                    "errors": errors if errors else None,
                },
                status=202,
            )

        messages.success(
            request,
            f"Campaign launched! Messages are being sent to {count} contacts in the background.",
        )
        return redirect('/jaivik-template/?step=analyticsTab#analyticsTab')

        # ── LEGACY THREADING IMPLEMENTATION (COMMENTED OUT — REPLACED BY AZURE QUEUE) ──
        # import concurrent.futures
        # from django.db import close_old_connections
        #
        # def process_contact_wrapper(contact):
        #     close_old_connections()
        #     try:
        #         return process_contact(contact)
        #     finally:
        #         close_old_connections()
        #
        # with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        #     futures = [executor.submit(process_contact_wrapper, contact) for contact in contacts]
        #     for future in concurrent.futures.as_completed(futures):
        #         success, error = future.result()
        #         if success:
        #             count += 1
        #         else:
        #             errors.append(error)
        
    if is_api:
        return JsonResponse({"error": "Method not allowed"}, status=405)
    return redirect('/jaivik-template/?step=campaignTab#campaignTab')

@csrf_exempt
def jaivik_history_api(request):
    """API to return history and live report of Jaivik/Jaivik campaign sent."""
    auth_err = _strict_jaivik_auth(request)
    if auth_err: return auth_err

    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    from .models import JaivikCampaignHistory, Message
    from django.db.models import Q, Count
    import re
    import datetime

    history_records = JaivikCampaignHistory.objects.select_related('contact').all().order_by('-sent_at')

    # Filter by specific template/campaign if provided
    template_id = (request.GET.get('template_id') or '').strip()
    if template_id:
        if not template_id.isdigit():
            return JsonResponse({"error": "Invalid template_id. Must be an integer."}, status=400)
        history_records = history_records.filter(template_id=int(template_id))

    campaign_run_id = (request.GET.get('campaign_run_id') or '').strip()
    if campaign_run_id:
        history_records = history_records.filter(campaign_run_id=campaign_run_id)

    # Filter by status (sent, delivered, read, failed)
    status_filter = (request.GET.get('status') or '').strip().lower()
    if status_filter:
        if status_filter not in ["sent", "delivered", "read", "failed"]:
            return JsonResponse({"error": "Invalid status. Allowed: sent, delivered, read, failed."}, status=400)
        history_records = history_records.filter(status__iexact=status_filter)

    # Search by phone or name
    search_query = (request.GET.get('search') or request.GET.get('q') or '').strip()
    if search_query:
        history_records = history_records.filter(
            Q(phone__icontains=search_query) | Q(name__icontains=search_query)
        )

    # Filter by date range (YYYY-MM-DD)
    date_from = (request.GET.get('date_from') or '').strip()
    if date_from:
        try:
            datetime.datetime.strptime(date_from, '%Y-%m-%d')
            history_records = history_records.filter(sent_at__date__gte=date_from)
        except ValueError:
            return JsonResponse({"error": "Invalid date_from format. Use YYYY-MM-DD."}, status=400)

    date_to = (request.GET.get('date_to') or '').strip()
    if date_to:
        try:
            datetime.datetime.strptime(date_to, '%Y-%m-%d')
            history_records = history_records.filter(sent_at__date__lte=date_to)
        except ValueError:
            return JsonResponse({"error": "Invalid date_to format. Use YYYY-MM-DD."}, status=400)

    # Collect wamids from error_message field
    wamid_map = {}
    wamids_to_lookup = []

    total_records_count = history_records.count()

    # Pagination parameters: ?page=1&page_size=50 (or ?limit=50)
    page_number = request.GET.get('page')
    page_size = request.GET.get('page_size') or request.GET.get('limit')

    if page_number or page_size:
        from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
        try:
            page_size = max(1, min(int(page_size or 50), 500))
        except (ValueError, TypeError):
            page_size = 50

        paginator = Paginator(history_records, page_size)
        try:
            page_obj = paginator.page(page_number or 1)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages if paginator.num_pages > 0 else 1)

        history_list = list(page_obj.object_list)
        pagination_info = {
            "current_page": page_obj.number,
            "total_pages": paginator.num_pages,
            "total_records": paginator.count,
            "page_size": page_size,
            "has_next": page_obj.has_next(),
            "has_previous": page_obj.has_previous(),
        }
    else:
        # Default backward-compatible fallback (latest 200 records)
        history_list = list(history_records[:200])
        pagination_info = {
            "current_page": 1,
            "total_pages": 1 if total_records_count <= 200 else (total_records_count + 199) // 200,
            "total_records": total_records_count,
            "page_size": len(history_list),
            "has_next": total_records_count > 200,
            "has_previous": False,
        }

    for rec in history_list:
        err = rec.error_message or ""
        match = re.search(r"wamid:([a-zA-Z0-9_\-\.=+/]+)", err)
        if match:
            wamid = match.group(1)
            wamid_map[rec.id] = wamid
            wamids_to_lookup.append(wamid)

    # Fetch live statuses from Message table populated by Meta Webhook
    msg_status_lookup = {}
    if wamids_to_lookup:
        messages_qs = Message.objects.filter(meta_message_id__in=wamids_to_lookup).values(
            'meta_message_id', 'status', 'delivered_at', 'read_at', 'error_message'
        )
        for m in messages_qs:
            msg_status_lookup[m['meta_message_id']] = m

    records_to_sync = []
    data = []
    for record in history_list:
        live_status = record.status
        wamid = wamid_map.get(record.id)
        meta_msg_info = msg_status_lookup.get(wamid) if wamid else None

        if meta_msg_info:
            meta_status = meta_msg_info.get("status", "").lower()
            if meta_status in ["delivered", "read", "failed", "sent"]:
                live_status = meta_status.capitalize()
                if live_status != record.status:
                    record.status = live_status
                    records_to_sync.append(record)

        if status_filter and live_status.lower() != status_filter:
            continue

        clean_error = ""
        if record.error_message:
            clean_error = re.sub(r"wamid:[a-zA-Z0-9_\-\.=+/]+", "", record.error_message).strip()
        if not clean_error and meta_msg_info and meta_msg_info.get("error_message"):
            clean_error = str(meta_msg_info.get("error_message")).strip()

        data.append({
            "id": record.id,
            "campaign_run_id": record.campaign_run_id,
            "phone": record.phone or (record.contact.phone if record.contact else ""),
            "name": record.name or (record.contact.name if record.contact else ""),
            "status": live_status,
            "wamid": wamid or "",
            "sent_at": record.sent_at.isoformat() if record.sent_at else None,
            "error_message": clean_error
        })

    if records_to_sync:
        try:
            JaivikCampaignHistory.objects.bulk_update(records_to_sync, ['status'], batch_size=100)
        except Exception as be:
            logger.debug(f"Non-critical bulk_update error in history api: {be}")

    # Compute accurate overall counts across the entire filtered queryset (not just current page)
    status_agg = history_records.values('status').annotate(c=Count('id'))
    raw_counts = {"sent": 0, "delivered": 0, "read": 0, "failed": 0}
    for row in status_agg:
        st = (row['status'] or '').lower()
        if st in raw_counts:
            raw_counts[st] += row['c']

    read_count = raw_counts["read"]
    delivered_count = raw_counts["delivered"]
    sent_count = raw_counts["sent"]
    failed_count = raw_counts["failed"]

    report = {
        "sent": sent_count,
        "delivered": delivered_count,
        "read": read_count,
        "failed": failed_count,
        "total": total_records_count
    }

    return JsonResponse({
        "success": True,
        "report": report,
        "pagination": pagination_info,
        "total_sent": sent_count,
        "total_failed": failed_count,
        "total_delivered": delivered_count,
        "total_read": read_count,
        "history": data
    })

import requests
import datetime
from rest_framework.views import APIView
from rest_framework.response import Response

class MetaTemplateAnalyticsView(APIView):
    """
    Fetch Template Analytics (Sent, Delivered, Read, Replied) directly from Meta Graph API.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        template_id = request.GET.get('template_id')
        template_name = request.GET.get('template_name')
        
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)
            
        # Enforce tenant isolation: strictly use the organization's WABA and token
        waba_id = getattr(waba, "waba_id", None)
        access_token = getattr(waba, "access_token", None)
        
        if not waba_id or not access_token:
            return Response({"error": "waba_id and access_token are required, or organization must have WABA connected"}, status=400)
            
        if not template_id and not template_name:
            return Response({"error": "Either template_id or template_name must be provided"}, status=400)
            
        # If template_name is provided but no ID, fetch the ID from Meta first
        if template_name and not template_id:
            templates_url = f"https://graph.facebook.com/v20.0/{waba_id}/message_templates"
            list_params = {"name": template_name, "access_token": access_token}
            
            try:
                list_res = requests.get(templates_url, params=list_params).json()
                
                if 'error' in list_res:
                    return Response({
                        "error": f"Meta API Error during name resolution: {list_res['error'].get('message', 'Unknown error')}"
                    }, status=400)
                    
                if 'data' in list_res and len(list_res['data']) > 0:
                    template_id = list_res['data'][0]['id']
                else:
                    return Response({"error": f"Template with name '{template_name}' not found on Meta."}, status=404)
            except Exception as e:
                return Response({"error": f"Failed to resolve template_name to ID: {str(e)}"}, status=500)
            
        # Determine date range: supports custom start_date/end_date (YYYY-MM-DD or timestamps) or days (7, 30, 60, 90)
        days = request.GET.get('days')
        req_start = request.GET.get('start_date')
        req_end = request.GET.get('end_date')

        now = datetime.datetime.now()

        if req_start and req_end:
            try:
                start_dt = datetime.datetime.strptime(str(req_start).split('T')[0], '%Y-%m-%d')
                end_dt = datetime.datetime.strptime(str(req_end).split('T')[0], '%Y-%m-%d').replace(hour=23, minute=59, second=59)
                start_time = int(start_dt.timestamp())
                end_time = int(end_dt.timestamp())
            except ValueError:
                try:
                    start_time = int(req_start)
                    end_time = int(req_end)
                except (ValueError, TypeError):
                    return Response({'error': 'Invalid start_date or end_date format. Use YYYY-MM-DD or UNIX timestamp.'}, status=400)

            # Meta limit: maximum 89 days range allowed
            max_seconds = 89 * 86400
            if (end_time - start_time) > max_seconds:
                start_time = end_time - max_seconds
        else:
            try:
                selected_days = int(days) if days and str(days).isdigit() else 30
            except (ValueError, TypeError):
                selected_days = 30
            # Meta Graph API hard-limits template analytics to strictly < 90 days
            # If 90 days requested, clamp to 89 days to prevent boundary error
            if selected_days >= 90:
                selected_days = 89
            
            # Match Meta's date window: Last N days includes today (e.g., Last 7 days = today + past 6 days)
            # Starting at midnight 00:00:00 of the start date
            start_date_midnight = (now - datetime.timedelta(days=selected_days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
            start_time = int(start_date_midnight.timestamp())
            end_time = int(now.timestamp())
        
        url = f"https://graph.facebook.com/v20.0/{waba_id}"
        params = {
            "fields": f"template_analytics.start({start_time}).end({end_time}).granularity(DAILY).template_ids({template_id}).limit(100)",
            "access_token": access_token
        }
        
        try:
            res = requests.get(url, params=params)
            data = res.json()
            
            if not res.ok or 'error' in data:
                error_obj = data.get('error', {})
                error_message = error_obj.get('message', 'Unknown Meta Graph API error')
                return Response({
                    "status": "error",
                    "error": error_message,
                    "details": error_obj
                }, status=res.status_code if res.status_code != 200 else 400)
                
            # Handle Pagination to get all days
            analytics_data = data.get('template_analytics', {})
            pages_fetched = 0
            while analytics_data and analytics_data.get('paging', {}).get('next'):
                next_url = analytics_data['paging']['next']
                next_res = requests.get(next_url)
                if not next_res.ok:
                    break
                next_data = next_res.json()
                pages_fetched += 1
                
                # Append data_points from next page to the original data
                if 'data' in next_data and len(next_data['data']) > 0 and 'data_points' in next_data['data'][0]:
                    if 'data' in analytics_data and len(analytics_data['data']) > 0:
                        if 'data_points' not in analytics_data['data'][0]:
                            analytics_data['data'][0]['data_points'] = []
                        analytics_data['data'][0]['data_points'].extend(next_data['data'][0].get('data_points', []))
                        
                # Update paging to continue loop
                analytics_data['paging'] = next_data.get('paging', {})
                
            return Response({"status": "success", "data": data})
            
        except Exception as e:
            return Response({
                "status": "error",
                "error": "Failed to fetch analytics from Meta",
                "details": str(e)
            }, status=500)


class WhatsAppBusinessProfileView(APIView):
    """
    GET  /api/waba/business-profile/  -> Fetch live WhatsApp Business Profile from Meta.
    POST /api/waba/business-profile/  -> Update live WhatsApp Business Profile on Meta.
    Strictly checks that WABA is connected.
    """
    permission_classes = [permissions.IsAuthenticated]

    def _get_waba_and_credentials(self, user):
        org, waba, err = _get_org_and_waba(user)
        if err:
            return None, None, Response({
                "status": "error",
                "error": err.get("error", "WABA not connected. Please connect WhatsApp first.")
            }, status=400)

        phone_number_id = getattr(waba, "phone_number_id", None)
        token = getattr(waba, "access_token", None)

        if not phone_number_id or not token:
            return None, None, Response({
                "status": "error",
                "error": "WABA phone_number_id or access_token is missing. Please re-authenticate."
            }, status=400)

        return phone_number_id, token, None

    def get(self, request):
        phone_number_id, token, err_resp = self._get_waba_and_credentials(request.user)
        if err_resp:
            return err_resp

        fields = "about,address,description,email,profile_picture_url,websites,vertical"
        url = f"{META_GRAPH_URL}/{phone_number_id}/whatsapp_business_profile?fields={fields}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }

        try:
            resp = requests.get(url, headers=headers, timeout=15)
            data = resp.json()
            if not resp.ok:
                err_msg = data.get("error", {}).get("message", "Meta Graph API error")
                return Response({"status": "error", "error": err_msg, "meta_error": data}, status=resp.status_code)

            profile_data = {}
            if "data" in data and len(data["data"]) > 0:
                profile_data = data["data"][0]

            return Response({
                "status": "success",
                "phone_number_id": phone_number_id,
                "profile": profile_data
            })
        except requests.RequestException as e:
            return Response({"status": "error", "error": f"Failed to contact Meta: {str(e)}"}, status=502)

    def post(self, request):
        phone_number_id, token, err_resp = self._get_waba_and_credentials(request.user)
        if err_resp:
            return err_resp

        payload = {
            "messaging_product": "whatsapp"
        }

        # ── 1. Handle Profile Picture Re-upload (file) ──────────────────────
        profile_pic_file = request.FILES.get("profile_picture")
        if profile_pic_file:
            import os
            app_id = os.environ.get("META_APP_ID")
            if not app_id:
                return Response({"status": "error", "error": "META_APP_ID is missing in server environment."}, status=500)

            # Step A: Initialize upload session with Meta
            init_url = f"{META_GRAPH_URL}/{app_id}/uploads"
            init_params = {
                "file_length": profile_pic_file.size,
                "file_type": profile_pic_file.content_type,
            }
            init_headers = {"Authorization": f"Bearer {token}"}

            try:
                init_resp = requests.post(init_url, params=init_params, headers=init_headers, timeout=15)
                if not init_resp.ok:
                    err_msg = init_resp.json().get("error", {}).get("message", "Meta upload init failed")
                    return Response({"status": "error", "error": f"Failed to start image upload: {err_msg}"}, status=400)

                session_id = init_resp.json().get("id")

                # Step B: Upload binary image to session
                upload_url = f"{META_GRAPH_URL}/{session_id}"
                upload_headers = {
                    "Authorization": f"OAuth {token}",
                    "file_offset": "0",
                }
                upload_resp = requests.post(upload_url, headers=upload_headers, data=profile_pic_file.read(), timeout=30)
                if not upload_resp.ok:
                    err_msg = upload_resp.json().get("error", {}).get("message", "Meta image upload failed")
                    return Response({"status": "error", "error": f"Failed to upload image: {err_msg}"}, status=400)

                pic_handle = upload_resp.json().get("h")
                if pic_handle:
                    payload["profile_picture_handle"] = pic_handle
            except requests.RequestException as exc:
                return Response({"status": "error", "error": f"Meta media upload API failed: {exc}"}, status=502)

        # ── 2. Handle Text Fields ───────────────────────────────────────────
        updatable_fields = ["about", "address", "description", "email", "vertical"]
        for field in updatable_fields:
            if field in request.data:
                payload[field] = str(request.data[field]).strip()

        # Handle websites (list of URLs or comma-separated string)
        if "websites" in request.data:
            websites_input = request.data["websites"]
            if isinstance(websites_input, list):
                payload["websites"] = [w.strip() for w in websites_input if w.strip()]
            elif isinstance(websites_input, str):
                import json
                try:
                    parsed = json.loads(websites_input)
                    if isinstance(parsed, list):
                        payload["websites"] = [w.strip() for w in parsed if w.strip()]
                    else:
                        payload["websites"] = [w.strip() for w in websites_input.split(",") if w.strip()]
                except Exception:
                    payload["websites"] = [w.strip() for w in websites_input.split(",") if w.strip()]

        url = f"{META_GRAPH_URL}/{phone_number_id}/whatsapp_business_profile"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }

        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=15)
            data = resp.json()
            if not resp.ok:
                err_msg = data.get("error", {}).get("message", "Meta Graph API error")
                return Response({"status": "error", "error": err_msg, "meta_error": data}, status=resp.status_code)

            return Response({
                "status": "success",
                "message": "WhatsApp Business Profile & Picture updated successfully on Meta.",
                "meta_response": data
            })
        except requests.RequestException as e:
            return Response({"status": "error", "error": f"Failed to contact Meta: {str(e)}"}, status=502)
