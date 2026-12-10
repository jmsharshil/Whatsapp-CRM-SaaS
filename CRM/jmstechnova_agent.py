import json
import logging
import os
import re
from typing import Optional

from django.conf import settings
from openai import AzureOpenAI

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# LIO FINANCE PREDEFINED FAQS
# ─────────────────────────────────────────────────────────────────────────────

PREDEFINED_FAQS = [
    # KYC & Verification
    {
        "id": "kyc_complete",
        "category": "kyc",
        "priority": 1,
        "question": "How do I complete my KYC and how long does it take?",
        "answer": (
            "Lio Finance offers 100% paperless eKYC. Keep your PAN, Aadhaar-linked mobile number, "
            "and a selfie/signature ready. Existing KRA-verified investors are usually verified within minutes; "
            "fresh eKYC typically takes 1–2 working days after eSign submission."
        ),
        "route": "/kyc",
        "route_label": "Check KYC Status",
        "keywords": ["kyc", "pan", "aadhaar", "esign", "kra", "verification", "pending", "time", "documents"],
    },
    {
        "id": "kyc_rejected",
        "category": "kyc",
        "priority": 2,
        "question": "Why was my KYC rejected or marked failed?",
        "answer": (
            "Common reasons for KYC rejection include a PAN/name mismatch with ITD records, "
            "Aadhaar not seeded with PAN, blurry photo/signature, or expired eSign window. "
            "You can review the exact status in the KYC screen and retry with updated details."
        ),
        "route": "/kyc",
        "route_label": "Retry KYC",
        "keywords": ["kyc rejected", "kyc failed", "invalid pan", "aadhaar not linked", "mismatch", "retry kyc"],
    },
    # Bank & AutoPay Mandate
    {
        "id": "bank_penny_drop",
        "category": "bank_mandate",
        "priority": 3,
        "question": "How does bank account verification (penny drop) work?",
        "answer": (
            "To verify ownership of your bank account as mandated by SEBI, Lio deposits a small test amount "
            "(typically ₹1) into your account and matches the bank account holder name with your PAN/KYC name. "
            "Ensure your account is active and the IFSC code is accurate."
        ),
        "route": "/dashboard",
        "route_label": "Manage Bank Accounts",
        "keywords": ["bank", "penny drop", "ifsc", "verify bank", "account holder", "primary bank", "failed bank"],
    },
    {
        "id": "autopay_mandate",
        "category": "bank_mandate",
        "priority": 4,
        "question": "What is an AutoPay / eNACH mandate and what is the limit?",
        "answer": (
            "An AutoPay mandate (eNACH / UPI AutoPay) securely authorizes Lio to debit your linked bank account "
            "automatically for investments and Smart Sweep transfers up to your approved limit. You can pause "
            "Smart Sweep or revoke your mandate anytime from the app with OTP verification."
        ),
        "route": "/smart-sweep",
        "route_label": "View Mandate & Sweep",
        "keywords": ["mandate", "autopay", "enach", "upi autopay", "limit", "validity", "revoke mandate", "cancel mandate"],
    },
    # Smart Sweep
    {
        "id": "smart_sweep_how",
        "category": "smart_sweep",
        "priority": 5,
        "question": "How does Smart Sweep work?",
        "answer": (
            "Smart Sweep monitors your linked bank balance against two rules you set: "
            "1) Sweep-In Threshold: when your bank balance exceeds this amount, surplus cash is moved into your chosen Liquid Mutual Fund. "
            "2) Sweep-Out Threshold: when your bank balance drops below this floor, funds are redeemed back to your bank account. "
            "You can choose Auto or Manual mode, or pause Smart Sweep anytime."
        ),
        "route": "/smart-sweep",
        "route_label": "Manage Smart Sweep",
        "keywords": ["smart sweep", "sweep in", "sweep out", "threshold", "surplus", "idle cash", "auto sweep", "manual sweep"],
    },
    {
        "id": "smart_sweep_not_trigger",
        "category": "smart_sweep",
        "priority": 6,
        "question": "Why did my Smart Sweep not trigger automatically?",
        "answer": (
            "Smart Sweep will not execute automatically if: "
            "(a) Smart Sweep is paused or inactive, "
            "(b) Mode is set to Manual instead of Auto, "
            "(c) Your bank balance is within your Sweep-In and Sweep-Out thresholds, or "
            "(d) Your AutoPay mandate is pending or revoked."
        ),
        "route": "/smart-sweep",
        "route_label": "Check Sweep Rules",
        "keywords": ["sweep not working", "sweep paused", "why sweep did not happen", "threshold", "auto mode"],
    },
    # Investments & Liquid Funds
    {
        "id": "returns_calculation",
        "category": "investment",
        "priority": 7,
        "question": "How are Bank vs Liquid Fund (Lio) projected returns calculated?",
        "answer": (
            "The comparison graph illustrates historical/indicative savings bank interest versus typical liquid fund yields "
            "over 1Y, 3Y, and 5Y horizons using your bank balance (or ₹1,00,000 for first-time onboarding preview). "
            "Note: Mutual fund investments are subject to market risks and returns are not guaranteed."
        ),
        "route": "/dashboard",
        "route_label": "View Returns Graph",
        "keywords": ["returns", "graph", "interest", "liquid fund", "bank vs lio", "compound", "7%", "4%", "calculation"],
    },
    {
        "id": "units_allotment",
        "category": "investment",
        "priority": 8,
        "question": "When will mutual fund units be allotted for my investment?",
        "answer": (
            "For Liquid Funds, once payment is realized before the AMC cut-off time (typically 3:00 PM on business days), "
            "units are allotted based on the applicable NAV as per SEBI cut-off rules—usually reflected within 1 business day. "
            "Orders placed after cut-off or on bank holidays receive the next business day NAV."
        ),
        "route": "/portfolio",
        "route_label": "Track Investments",
        "keywords": ["units", "allotment", "nav", "investment pending", "processing", "cut off time", "folio"],
    },
    {
        "id": "payment_debited_failed",
        "category": "investment",
        "priority": 9,
        "question": "Money was debited from my bank, but my investment order failed. What happens next?",
        "answer": (
            "If your bank account was debited and the order failed or could not be processed by the AMC/gateway, "
            "the amount is automatically refunded to your source bank account within 3–5 working days. "
            "If it has been more than 5 working days, please escalate to our support team with your Order Reference."
        ),
        "route": "/portfolio",
        "route_label": "View Order History",
        "keywords": ["payment failed", "money debited", "refund", "failed order", "stuck payment", "upi failed"],
    },
    # Withdrawals & Instant Redemption
    {
        "id": "instant_withdrawal",
        "category": "withdrawal",
        "priority": 10,
        "question": "How do Instant Withdrawal and Regular Redemption work?",
        "answer": (
            "As per SEBI Instant Access Facility rules for eligible Liquid Funds, you can withdraw up to ₹50,000 or 90% "
            "of your folio value per day (whichever is lower) instantly via IMPS (usually within minutes). "
            "Any amount above the instant cap is automatically processed as a Regular/Deferred redemption and credited "
            "to your primary bank account in T+1 working days."
        ),
        "route": "/portfolio",
        "route_label": "Track Withdrawals",
        "keywords": ["withdraw", "withdrawal", "instant redemption", "regular", "split", "50000", "90%", "imps", "payout", "deferred", "t+1"],
    },
    {
        "id": "exit_load",
        "category": "withdrawal",
        "priority": 11,
        "question": "Is there any exit load on Liquid Fund withdrawals?",
        "answer": (
            "SEBI mandates a graded exit load on Liquid Funds for redemptions within the first 6 days of unit allotment "
            "(starting around 0.0070% on Day 1 down to 0.0045% on Day 6). From Day 7 onward, there is ZERO exit load."
        ),
        "route": "/portfolio",
        "route_label": "View Holdings",
        "keywords": ["exit load", "charges", "fees", "liquid fund withdrawal fee", "7 days", "penalty"],
    },
    # Nominee & Compliance
    {
        "id": "nominee",
        "category": "nominee",
        "priority": 12,
        "question": "How do I add, update, or opt out of a nominee?",
        "answer": (
            "You can add up to 3 nominees (total allocation must equal 100%) or submit a formal SEBI nominee opt-out "
            "declaration directly from your Profile / Mutual Fund Account settings. Previous nominee versions are safely "
            "archived for audit compliance."
        ),
        "route": "/dashboard",
        "route_label": "Update Nominees",
        "keywords": ["nominee", "opt out", "allocation", "update nominee", "sebi nominee", "mf account"],
    },
    # Security, MPIN & SIM Binding
    {
        "id": "mpin_reset",
        "category": "security",
        "priority": 13,
        "question": "My MPIN is locked or I forgot my 4-digit MPIN. How do I reset it?",
        "answer": (
            "For your security, 3 consecutive incorrect MPIN entries lock your account for 15 minutes. "
            "You can either wait 15 minutes or tap \"Forgot MPIN\" on the login screen to receive a secure "
            "reset verification code on your registered email and set a new MPIN."
        ),
        "route": "/forgot-mpin",
        "route_label": "Reset MPIN",
        "keywords": ["mpin", "forgot mpin", "reset mpin", "locked", "account locked", "15 minutes", "wrong pin"],
    },
    {
        "id": "sim_binding",
        "category": "security",
        "priority": 14,
        "question": "Why do I need SIM binding or how do I switch to a new phone?",
        "answer": (
            "Lio uses hardware device binding and SIM binding to ensure only your verified mobile device and "
            "registered SIM can authorize financial transactions. If you changed or lost your phone, please request "
            "a Device Unbind through our human support team after identity verification."
        ),
        "route": "/dashboard",
        "route_label": "Security Settings",
        "keywords": ["sim binding", "new phone", "lost phone", "device bound", "unbind device", "another device"],
    },
    {
        "id": "holdings_statement",
        "category": "investment",
        "priority": 15,
        "question": "How can I download my Holdings Statement or transaction report?",
        "answer": (
            "Go to Portfolio / Reports in the Lio app to filter your holdings by date, scheme, or folio "
            "and download an official PDF or Excel statement instantly."
        ),
        "route": "/portfolio",
        "route_label": "Download Statements",
        "keywords": ["statement", "download", "pdf", "excel", "report", "tax report", "holdings statement", "cas"],
    },
    {
        "id": "otp_issue",
        "category": "security",
        "priority": 16,
        "question": "I am not receiving my OTP. What should I do?",
        "answer": (
            "Check your mobile signal, ensure DND/SMS blocking is not filtering transactional SMS, and confirm "
            "you are entering your registered mobile number. After 3 failed OTP attempts, OTP verification pauses "
            "for 15 minutes for security."
        ),
        "route": "/dashboard",
        "route_label": "Account Settings",
        "keywords": ["otp", "not receiving otp", "sms", "verification code", "otp locked", "resend otp"],
    },
]

SYSTEM_PROMPT = """You are Lio AI Support, the official customer support assistant for Lio Finance (an Indian digital wealth & Liquid Mutual Fund Smart Sweep platform).

STRICT RULES:
1. Ground every answer strictly in USER_ACCOUNT_CONTEXT and LIOFIN_KNOWLEDGE_BASE (which includes curated FAQs and uploaded PDF policy chunks). Never invent order IDs, amounts, dates, or policies that are not in the context.
2. When answering from an uploaded PDF chunk, preserve exact timelines, fees, SLA numbers, and rules accurately, and mention the source document title/page when helpful.
3. Never ask for or output raw PAN, Aadhaar, full bank account numbers, MPIN, OTPs, or passwords.
4. SEBI COMPLIANCE: Never recommend specific mutual funds/stocks, never give personalized investment or tax advice, and never promise guaranteed returns. Always keep projections indicative.
5. LANGUAGE POLICY (STRICT): Understand customer messages written in ANY language (English, Hindi, Hinglish, Gujarati, Marathi, Tamil, Telugu, etc.) and record the customer's input language in "detected_language". However, ALWAYS write your "reply", "actions" labels, and "quick_replies" STRICTLY in clear, simple English ONLY — never reply in Hindi, Hinglish, Gujarati, or any other language. Always keep currency in Indian Rupees (₹).
6. VISION / SCREENSHOTS: If the customer attaches a payment/UPI/KYC screenshot, read the visible error message, status, amount, or UTR reference to diagnose their issue against USER_ACCOUNT_CONTEXT. NEVER transcribe full card numbers, CVVs, PINs, OTPs, raw PAN, or raw Aadhaar from an image.
7. Keep answers concise (2-5 crisp sentences or short bullets), warm, and clear.
8. You cannot move money, unbind devices, or change MPIN yourself — guide the user using safe deep-link actions or offer to escalate to a human agent. Do NOT suggest or include Smart Sweep questions in "quick_replies".
9. Return ONLY a valid JSON object with this exact schema:
{
  "reply": "Clear, helpful response strictly in English ONLY (even if the customer wrote in Hindi, Hinglish, Gujarati, or another language)",
  "detected_language": "en|hi|hinglish|gu|mr|ta|te|other",
  "category": "one of: onboarding, kyc, bank_mandate, investment, withdrawal, smart_sweep, security, other",
  "intent": "short_snake_case_intent",
  "suggest_escalation": false,
  "actions": [{"label": "English button label", "route": "/kyc"}],
  "quick_replies": ["English follow-up question 1", "English follow-up question 2"]
}
Only use routes from: /dashboard, /kyc, /invest, /portfolio, /smart-sweep, /notifications, /forgot-mpin.
"""


def _build_knowledge_base_text() -> str:
    lines = ["LIOFIN_KNOWLEDGE_BASE (Curated FAQs):"]
    for faq in PREDEFINED_FAQS:
        lines.append(
            f"- [{faq['category']}] Q: {faq['question']}\n"
            f"  A: {faq['answer']} (Route: {faq['route']} - {faq['route_label']})"
        )
    return "\n".join(lines)


def _normalize_text(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s%₹+]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def match_predefined_faq(user_text: str) -> Optional[dict]:
    """
    Match user_text against PREDEFINED_FAQS.
    1. Exact normalized question match.
    2. Keyword scoring (multi-word keyword matches score higher than single words).
    Returns the best matching FAQ dict if above threshold, else None.
    """
    norm_input = _normalize_text(user_text)
    if not norm_input:
        return None

    # 1. Exact question match
    for faq in PREDEFINED_FAQS:
        if _normalize_text(faq["question"]) == norm_input:
            return faq

    # 2. Keyword scoring
    input_tokens = set(norm_input.split())
    best_faq = None
    best_score = 0

    for faq in PREDEFINED_FAQS:
        score = 0
        for kw in faq.get("keywords", []):
            norm_kw = _normalize_text(kw)
            if not norm_kw:
                continue
            if " " in norm_kw:
                # Multi-word phrase match — strong signal
                if norm_kw in norm_input:
                    score += 4
            else:
                # Single-word token match
                if norm_kw in input_tokens:
                    score += 2

        if score > best_score or (
            score == best_score
            and score > 0
            and best_faq is not None
            and faq["priority"] < best_faq["priority"]
        ):
            best_score = score
            best_faq = faq

    # Require at least 2 points (at least one exact keyword or phrase match)
    if best_faq and best_score >= 2:
        return best_faq

    return None


def _get_openai_client() -> AzureOpenAI:
    api_key = getattr(settings, "OPENAI_API_KEY", None) or os.environ.get("OPENAI_API_KEY")
    endpoint = getattr(settings, "ENDPOINT_URL", None) or os.environ.get("ENDPOINT_URL")
    return AzureOpenAI(
        api_key=api_key,
        api_version="2024-02-15-preview",
        azure_endpoint=endpoint,
    )


def _markdown_to_whatsapp(text: str) -> str:
    text = re.sub(r"\*\*(.*?)\*\*", r"*\1*", text)
    text = re.sub(r"__(.*?)__", r"*\1*", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    return text.strip()


def ask_llm_fallback(user_text: str, conversation=None) -> str:
    """Call Azure OpenAI gpt-4o-mini for questions outside predefined FAQs."""
    system_content = f"{SYSTEM_PROMPT}\n\n{_build_knowledge_base_text()}"
    messages = [{"role": "system", "content": system_content}]

    # Include recent conversation history (up to last 6 messages) for context
    if conversation is not None:
        try:
            from CRM.models import Message

            recent_msgs = list(
                Message.objects.filter(conversation=conversation)
                .order_by("-created_at")[:6]
            )
            recent_msgs.reverse()
            # Avoid duplicating the current inbound message if it's already the last one
            if recent_msgs and recent_msgs[-1].direction == "inbound" and (recent_msgs[-1].content or "").strip() == user_text.strip():
                recent_msgs = recent_msgs[:-1]

            for m in recent_msgs:
                if not m.content:
                    continue
                role = "user" if m.direction == "inbound" else "assistant"
                messages.append({"role": role, "content": m.content})
        except Exception as e:
            logger.warning("[jmstechnova_agent] Could not load history: %s", e)

    messages.append({"role": "user", "content": user_text})

    try:
        client = _get_openai_client()
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            temperature=0.3,
            max_tokens=500,
            response_format={"type": "json_object"},
        )
        raw_content = resp.choices[0].message.content or ""
        try:
            parsed = json.loads(raw_content)
            reply = parsed.get("reply") or raw_content
        except json.JSONDecodeError:
            reply = raw_content
        return _markdown_to_whatsapp(reply)
    except Exception as e:
        logger.exception("[jmstechnova_agent] LLM fallback failed: %s", e)
        return "Sorry, I'm unable to process your request right now. Please try again in a moment."


def get_jmstechnova_agent_reply(user_text: str, conversation=None) -> str:
    """
    Main agent entry point:
    1. Check predefined Lio Finance FAQs first.
    2. If matched, return the exact predefined answer.
    3. Otherwise, fall back to LLM (Azure OpenAI).
    """
    faq = match_predefined_faq(user_text)
    if faq:
        logger.info("[jmstechnova_agent] Matched predefined FAQ: %s", faq["id"])
        return faq["answer"]

    logger.info("[jmstechnova_agent] No FAQ match; routing to LLM fallback.")
    return ask_llm_fallback(user_text, conversation=conversation)
