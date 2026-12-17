import csv
import io
import json
import re

from django.db import transaction
from django.db.models import Count
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt


def _strict_jaivik_auth(request):
    auth_header = request.headers.get("Authorization", "")
    phone_number_id = None
    if auth_header.startswith("Bearer "):
        phone_number_id = auth_header.replace("Bearer ", "").strip()

    if not phone_number_id:
        phone_number_id = request.GET.get("auth") or request.POST.get("auth")

    if phone_number_id != "1232951769906831":
        return JsonResponse(
            {"error": "Unauthorized. Strict Jaivik authentication required."},
            status=403,
        )
    return None


def _import_csv_into_list(csv_file, contact_list):
    """Parse an uploaded CSV (1, 2, or 3+ columns) and upsert contacts into contact_list."""
    from CRM.models import JaivikContact

    raw_bytes = csv_file.read()
    try:
        file_data = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        file_data = raw_bytes.decode("latin-1")
    csv_data = csv.reader(io.StringIO(file_data))

    added = 0
    updated = 0

    def _upsert(row):
        nonlocal added, updated
        if not row:
            return
        raw_phone = (row[0] or "").strip()
        clean_phone = re.sub(r"\D", "", raw_phone)
        if not clean_phone:
            return
        name = (row[1] or "").strip() if len(row) > 1 else ""
        address = (row[2] or "").strip() if len(row) > 2 else ""
        _, created = JaivikContact.objects.update_or_create(
            contact_list=contact_list,
            phone=clean_phone,
            defaults={"name": name, "address": address},
        )
        if created:
            added += 1
        else:
            updated += 1

    first_row = next(csv_data, None)
    if first_row and any(cell.strip() for cell in first_row):
        if not any(c.isalpha() for c in first_row[0]):
            _upsert(first_row)

    for row in csv_data:
        _upsert(row)

    return added, updated


@csrf_exempt
def jaivik_lists_view(request):
    """
    GET  /api/jaivik/lists/        -> List all uploaded CSV contact lists (for dropdown)
    POST /api/jaivik/lists/        -> Upload a new CSV as a new contact list
    POST /api/jaivik/lists/upload/ -> Alias for uploading a new CSV
    """
    auth_err = _strict_jaivik_auth(request)
    if auth_err:
        return auth_err

    from CRM.models import JaivikContactList

    if request.method == "GET":
        lists = JaivikContactList.objects.annotate(contact_count=Count("contacts")).order_by("-updated_at", "-id")
        data = [
            {
                "id": lst.id,
                "name": lst.name,
                "file_name": lst.file_name,
                "contact_count": lst.contact_count,
                "created_at": lst.created_at.isoformat() if lst.created_at else None,
                "updated_at": lst.updated_at.isoformat() if lst.updated_at else None,
            }
            for lst in lists
        ]
        return JsonResponse({"success": True, "lists": data})

    if request.method == "POST":
        csv_file = request.FILES.get("csv_file")
        if not csv_file:
            return JsonResponse({"error": "Please upload a CSV file (csv_file)."}, status=400)
        if not csv_file.name.lower().endswith(".csv"):
            return JsonResponse({"error": "File is not a valid CSV."}, status=400)

        list_name = (request.POST.get("name") or "").strip()
        if not list_name:
            list_name = csv_file.name.rsplit(".", 1)[0]

        try:
            with transaction.atomic():
                contact_list = JaivikContactList.objects.create(
                    name=list_name[:255],
                    file_name=csv_file.name[:255],
                )
                added, updated = _import_csv_into_list(csv_file, contact_list)
            total = contact_list.contacts.count()
            return JsonResponse(
                {
                    "success": True,
                    "list": {
                        "id": contact_list.id,
                        "name": contact_list.name,
                        "file_name": contact_list.file_name,
                        "contact_count": total,
                        "created_at": contact_list.created_at.isoformat(),
                        "updated_at": contact_list.updated_at.isoformat(),
                    },
                    "imported_count": added + updated,
                    "added_count": added,
                    "updated_count": updated,
                },
                status=201,
            )
        except Exception as e:
            return JsonResponse({"error": f"Error processing CSV: {str(e)}"}, status=500)

    return JsonResponse({"error": "Method not allowed"}, status=405)


@csrf_exempt
def jaivik_list_detail_view(request, pk):
    """
    GET            /api/jaivik/lists/<pk>/ -> Get list details + all contacts
    PUT/PATCH/POST /api/jaivik/lists/<pk>/ -> Rename list and/or replace CSV contacts
    DELETE         /api/jaivik/lists/<pk>/ -> Delete list & its contacts
    """
    auth_err = _strict_jaivik_auth(request)
    if auth_err:
        return auth_err

    from CRM.models import JaivikContactList

    contact_list = JaivikContactList.objects.filter(pk=pk).first()
    if not contact_list:
        return JsonResponse({"error": "Contact list not found"}, status=404)

    if request.method == "GET":
        contacts = list(
            contact_list.contacts.all().order_by("id").values("id", "phone", "name", "address")
        )
        return JsonResponse(
            {
                "success": True,
                "list": {
                    "id": contact_list.id,
                    "name": contact_list.name,
                    "file_name": contact_list.file_name,
                    "contact_count": len(contacts),
                    "created_at": contact_list.created_at.isoformat() if contact_list.created_at else None,
                    "updated_at": contact_list.updated_at.isoformat() if contact_list.updated_at else None,
                },
                "contacts": contacts,
            }
        )

    if request.method in ("PUT", "PATCH", "POST"):
        new_name = ""
        csv_file = request.FILES.get("csv_file")
        if request.content_type and "application/json" in request.content_type:
            try:
                body = json.loads(request.body.decode("utf-8") or "{}")
                new_name = (body.get("name") or "").strip()
            except Exception:
                return JsonResponse({"error": "Invalid JSON body"}, status=400)
        else:
            new_name = (request.POST.get("name") or "").strip()

        if new_name:
            contact_list.name = new_name[:255]

        added = 0
        updated = 0
        if csv_file:
            if not csv_file.name.lower().endswith(".csv"):
                return JsonResponse({"error": "File is not a valid CSV."}, status=400)
            try:
                with transaction.atomic():
                    contact_list.contacts.all().delete()
                    contact_list.file_name = csv_file.name[:255]
                    added, updated = _import_csv_into_list(csv_file, contact_list)
            except Exception as e:
                return JsonResponse({"error": f"Error processing CSV: {str(e)}"}, status=500)

        contact_list.save()
        total = contact_list.contacts.count()
        return JsonResponse(
            {
                "success": True,
                "list": {
                    "id": contact_list.id,
                    "name": contact_list.name,
                    "file_name": contact_list.file_name,
                    "contact_count": total,
                    "created_at": contact_list.created_at.isoformat() if contact_list.created_at else None,
                    "updated_at": contact_list.updated_at.isoformat() if contact_list.updated_at else None,
                },
                "imported_count": added + updated if csv_file else total,
            }
        )

    if request.method == "DELETE":
        contact_list.delete()
        return JsonResponse({"success": True, "deleted_id": pk})

    return JsonResponse({"error": "Method not allowed"}, status=405)


@csrf_exempt
def jaivik_list_contacts_view(request, pk):
    """
    POST /api/jaivik/lists/<pk>/contacts/
    Append 1 or multiple new numbers to an existing contact list.
    Accepts:
      - JSON: {"contacts": [{"phone": "...", "name": "...", "address": "..."}]}
      - JSON: {"phones": ["+91 98765 43210", "9876543211"]}
      - FormData: csv_file (appends without deleting existing contacts)
    """
    auth_err = _strict_jaivik_auth(request)
    if auth_err:
        return auth_err

    from CRM.models import JaivikContactList, JaivikContact

    contact_list = JaivikContactList.objects.filter(pk=pk).first()
    if not contact_list:
        return JsonResponse({"error": "Contact list not found"}, status=404)

    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    added = 0
    updated = 0

    csv_file = request.FILES.get("csv_file")
    if csv_file:
        if not csv_file.name.lower().endswith(".csv"):
            return JsonResponse({"error": "File is not a valid CSV."}, status=400)
        try:
            added, updated = _import_csv_into_list(csv_file, contact_list)
        except Exception as e:
            return JsonResponse({"error": f"Error processing CSV: {str(e)}"}, status=500)
    else:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except Exception:
            return JsonResponse({"error": "Invalid JSON body"}, status=400)

        items = []
        if isinstance(body.get("contacts"), list):
            items = body["contacts"]
        elif isinstance(body.get("phones"), list):
            items = [{"phone": p, "name": "", "address": ""} for p in body["phones"]]
        elif body.get("phone"):
            items = [body]
        else:
            return JsonResponse({"error": "Provide 'contacts' list, 'phones' list, or 'csv_file'."}, status=400)

        for item in items:
            if not isinstance(item, dict):
                continue
            clean_phone = re.sub(r"\D", "", str(item.get("phone") or ""))
            if not clean_phone:
                continue
            name = str(item.get("name") or "").strip()[:255]
            address = str(item.get("address") or "").strip()[:500]
            _, created = JaivikContact.objects.update_or_create(
                contact_list=contact_list,
                phone=clean_phone,
                defaults={"name": name, "address": address},
            )
            if created:
                added += 1
            else:
                updated += 1

    contact_list.save(update_fields=["updated_at"])
    total = contact_list.contacts.count()
    return JsonResponse(
        {
            "success": True,
            "added_count": added,
            "updated_count": updated,
            "total_contacts": total,
        }
    )


@csrf_exempt
def jaivik_list_contact_delete_view(request, pk, contact_id):
    """DELETE /api/jaivik/lists/<pk>/contacts/<contact_id>/ -> Remove 1 contact from list."""
    auth_err = _strict_jaivik_auth(request)
    if auth_err:
        return auth_err

    from CRM.models import JaivikContactList, JaivikContact

    contact_list = JaivikContactList.objects.filter(pk=pk).first()
    if not contact_list:
        return JsonResponse({"error": "Contact list not found"}, status=404)

    if request.method != "DELETE":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    deleted_count, _ = JaivikContact.objects.filter(pk=contact_id, contact_list=contact_list).delete()
    if not deleted_count:
        return JsonResponse({"error": "Contact not found in this list"}, status=404)

    contact_list.save(update_fields=["updated_at"])
    return JsonResponse(
        {
            "success": True,
            "deleted_contact_id": contact_id,
            "total_contacts": contact_list.contacts.count(),
        }
    )
