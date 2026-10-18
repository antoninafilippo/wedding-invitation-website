"""
Create Wedding 2027 guest-management backups and final RSVP forms.

Safety rules:
- Does NOT modify, trash, move, or unlink original preliminary forms.
- Does NOT update index.html or form_links.json (production RSVP links stay intact).
- Writes registry/manifest under private_data/ only (gitignored).
- Uses a separate OAuth token file so existing scripts keep working.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import shutil
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload

from create_google_form import build_form_item, build_question_request

SCOPES = [
    "https://www.googleapis.com/auth/forms.body",
    "https://www.googleapis.com/auth/forms.responses.readonly",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/spreadsheets",
]

ROOT = Path(__file__).resolve().parent
CREDS_FILE = ROOT / "credentials.json"
TOKEN_FILE = ROOT / "token_guest_management.json"
FORM_LINKS_FILE = ROOT / "form_links.json"
PRIVATE_DATA = ROOT / "private_data"
REGISTRY_FILE = PRIVATE_DATA / "google_guest_management.json"
LOCAL_EXPORT_DIR = PRIVATE_DATA / "google_backups"

ROOT_FOLDER_NAME = "Wedding 2027 – Guest Management"
SUBFOLDERS = {
    "original_backup": "01 – Original Forms (Backup)",
    "final_forms": "02 – Final RSVP Forms",
    "response_backups": "03 – Response Backups",
}

DEADLINE_NOTE_EN = "Please reply by 15 January 2027."
DEADLINE_NOTE_IT = "Vi chiediamo di rispondere entro il 15 gennaio 2027."
DEADLINE_NOTE_UK = "Будь ласка, дайте відповідь до 15 січня 2027 року."


def configure_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def get_credentials() -> Credentials:
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError:
                creds = None
        else:
            creds = None
        if creds is None:
            if not CREDS_FILE.exists():
                raise FileNotFoundError(f"Missing OAuth client file: {CREDS_FILE}")
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds


def load_active_forms() -> list[dict]:
    payload = json.loads(FORM_LINKS_FILE.read_text(encoding="utf-8"))
    forms = payload.get("forms", [])
    if len(forms) != 3:
        raise ValueError(f"Expected 3 active forms in {FORM_LINKS_FILE}, found {len(forms)}")
    return forms


def ensure_drive_folder(drive, name: str, parent_id: str | None = None) -> dict:
    query = (
        f"name = '{name.replace(chr(39), chr(92) + chr(39))}' "
        "and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    if parent_id:
        query += f" and '{parent_id}' in parents"
    else:
        query += " and 'root' in parents"
    existing = (
        drive.files()
        .list(q=query, spaces="drive", fields="files(id,name,webViewLink)", pageSize=10)
        .execute()
        .get("files", [])
    )
    if existing:
        return existing[0]
    body = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if parent_id:
        body["parents"] = [parent_id]
    return (
        drive.files()
        .create(body=body, fields="id,name,webViewLink")
        .execute()
    )


def setup_folder_tree(drive) -> dict:
    root = ensure_drive_folder(drive, ROOT_FOLDER_NAME)
    folders = {"root": root}
    for key, name in SUBFOLDERS.items():
        folders[key] = ensure_drive_folder(drive, name, parent_id=root["id"])
    return folders


def move_file_to_folder(drive, file_id: str, folder_id: str) -> None:
    meta = drive.files().get(fileId=file_id, fields="parents").execute()
    previous = ",".join(meta.get("parents", []))
    drive.files().update(
        fileId=file_id,
        addParents=folder_id,
        removeParents=previous,
        fields="id,parents",
    ).execute()


def list_all_responses(forms_service, form_id: str) -> list[dict]:
    responses: list[dict] = []
    page_token = None
    while True:
        page = (
            forms_service.forms()
            .responses()
            .list(formId=form_id, pageSize=500, pageToken=page_token)
            .execute()
        )
        responses.extend(page.get("responses", []))
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    return responses


def build_question_map(forms_service, form_id: str) -> dict[str, str]:
    form = forms_service.forms().get(formId=form_id).execute()
    question_map = {}
    for item in form.get("items", []):
        question_item = item.get("questionItem")
        if not question_item:
            continue
        question = question_item.get("question", {})
        question_id = question.get("questionId")
        if question_id:
            question_map[question_id] = item.get("title", question_id)
    return question_map, form


def parse_answer_value(answer: dict) -> str:
    if "textAnswers" in answer:
        return " | ".join(
            text.get("value", "")
            for text in answer["textAnswers"].get("answers", [])
            if text.get("value")
        )
    if "fileUploadAnswers" in answer:
        return " | ".join(
            file_item.get("fileId", "")
            for file_item in answer["fileUploadAnswers"].get("answers", [])
            if file_item.get("fileId")
        )
    return json.dumps(answer, ensure_ascii=False)


def flatten_responses(question_map: dict[str, str], responses: list[dict]) -> tuple[list[str], list[dict]]:
    question_titles = list(dict.fromkeys(question_map.values()))
    headers = [
        "response_id",
        "create_time",
        "last_submitted_time",
        *question_titles,
    ]
    rows = []
    for response in responses:
        row = {
            "response_id": response.get("responseId", ""),
            "create_time": response.get("createTime", ""),
            "last_submitted_time": response.get("lastSubmittedTime", ""),
        }
        for title in question_titles:
            row[title] = ""
        for answer in response.get("answers", {}).values():
            qid = answer.get("questionId", "")
            title = question_map.get(qid, qid)
            row[title] = parse_answer_value(answer)
        rows.append(row)
    return headers, rows


def write_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def upload_csv_as_sheet(drive, csv_path: Path, name: str, parent_id: str) -> dict:
    media = MediaFileUpload(str(csv_path), mimetype="text/csv", resumable=True)
    return (
        drive.files()
        .create(
            body={
                "name": name,
                "mimeType": "application/vnd.google-apps.spreadsheet",
                "parents": [parent_id],
            },
            media_body=media,
            fields="id,name,webViewLink",
        )
        .execute()
    )


def upload_file(drive, path: Path, name: str, parent_id: str, mime_type: str) -> dict:
    media = MediaFileUpload(str(path), mimetype=mime_type, resumable=True)
    return (
        drive.files()
        .create(
            body={"name": name, "parents": [parent_id]},
            media_body=media,
            fields="id,name,webViewLink",
        )
        .execute()
    )


def backup_private_data(drive, folder_id: str, stamp: str) -> dict:
    LOCAL_EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = LOCAL_EXPORT_DIR / f"private_data_snapshot_{stamp}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in PRIVATE_DATA.rglob("*"):
            if not path.is_file():
                continue
            if path.name.startswith("_tmp"):
                continue
            if path.resolve() == zip_path.resolve():
                continue
            # Skip nested zip snapshots to avoid recursion growth.
            if path.suffix == ".zip" and path.parent == LOCAL_EXPORT_DIR:
                continue
            archive.write(path, arcname=str(path.relative_to(PRIVATE_DATA)))
    uploaded = upload_file(
        drive,
        zip_path,
        f"private_data_snapshot_{stamp}.zip",
        folder_id,
        "application/zip",
    )
    return {
        "local_zip": str(zip_path.relative_to(ROOT)),
        "drive_file_id": uploaded["id"],
        "drive_url": uploaded.get("webViewLink", ""),
    }


def create_form(forms_service, form_data: dict) -> dict:
    result = forms_service.forms().create(body={"info": {"title": form_data["title"]}}).execute()
    form_id = result["formId"]
    responder_uri = result.get("responderUri")

    requests = [
        {
            "updateFormInfo": {
                "info": {"description": form_data["description"]},
                "updateMask": "description",
            }
        }
    ]
    for index, question in enumerate(form_data["questions"]):
        requests.append(build_question_request(question, index))
    forms_service.forms().batchUpdate(formId=form_id, body={"requests": requests}).execute()

    created = forms_service.forms().get(formId=form_id).execute()
    section_ids = {
        question["id"]: created["items"][index]["itemId"]
        for index, question in enumerate(form_data["questions"])
        if question["type"] == "SECTION"
    }
    navigation_requests = []
    for index, question in enumerate(form_data["questions"]):
        has_navigation = question["type"] == "RADIO" and any(
            isinstance(option, dict) for option in question.get("options", [])
        )
        if has_navigation:
            navigation_requests.append(
                {
                    "updateItem": {
                        "item": build_form_item(question, section_ids=section_ids),
                        "location": {"index": index},
                        "updateMask": "questionItem.question.choiceQuestion.options",
                    }
                }
            )
    if navigation_requests:
        forms_service.forms().batchUpdate(
            formId=form_id, body={"requests": navigation_requests}
        ).execute()

    return {
        "code": form_data["code"],
        "name": form_data["name"],
        "title": form_data["title"],
        "form_id": form_id,
        "url": responder_uri,
        "edit_url": f"https://docs.google.com/forms/d/{form_id}/edit",
    }


def final_form_definitions() -> list[dict]:
    return [
        {
            "code": "en",
            "name": "English",
            "title": "Wedding 2027 – Final RSVP – English",
            "description": (
                "Dear friends,\n\n"
                "Thank you for your earlier reply. We can now share the venue: Eco-resort Izki, "
                "in the Carpathians (Zakarpattia), Ukraine. The celebration runs from Friday 14 May "
                "to Monday 17 May 2027 (wedding on Saturday 15 May).\n\n"
                f"{DEADLINE_NOTE_EN} Flight details can stay approximate if you have not booked yet.\n\n"
                "Privacy note: we will use this information only to organise our wedding and communicate "
                "with you about it. We will keep it private and delete it when it is no longer needed."
            ),
            "questions": [
                {"title": "Full name of the person completing this form", "required": True, "type": "TEXT"},
                {
                    "title": "Final confirmation: will you join us in Izki, 14–17 May 2027?",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        {"value": "Yes, we will attend", "goToSectionId": "en_party"},
                        {"value": "No, we cannot attend", "goToSectionId": "en_decline"},
                    ],
                },
                {"id": "en_party", "title": "Your party & weekend", "type": "SECTION"},
                {
                    "title": "How many guests in total, including you?",
                    "required": True,
                    "type": "RADIO",
                    "options": ["1", "2", "3", "4", "5 or more"],
                },
                {
                    "title": "Names of accompanying guests (and children’s ages at the wedding, if any)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Which parts of the weekend do you expect to attend?",
                    "required": True,
                    "type": "CHECKBOX",
                    "options": [
                        "Friday 14 May – arrival / welcome",
                        "Saturday 15 May – wedding day",
                        "Sunday 16 May – Ukrainian BBQ",
                        "Monday 17 May – departure",
                        "Not sure yet",
                    ],
                },
                {
                    "title": "Accommodation needs at the venue (nights of 14–16 May are covered by us when you stay for the celebration)",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        "We will stay at Izki for the celebration nights",
                        "We will arrange our own accommodation nearby",
                        "Not sure yet",
                    ],
                },
                {"id": "en_travel", "title": "Travel planning", "type": "SECTION"},
                {
                    "title": "City and country you will travel from",
                    "required": True,
                    "type": "TEXT",
                },
                {
                    "title": "Expected main travel method to reach the region",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        "Flight + road transfer",
                        "Train + road transfer",
                        "Car / own transport",
                        "Other / not sure yet",
                    ],
                },
                {
                    "title": "Preferred arrival airport (if flying)",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Budapest (BUD)",
                        "Kraków (KRK)",
                        "Cluj-Napoca (CLJ)",
                        "Other",
                        "Not flying / not applicable",
                    ],
                },
                {
                    "title": "Flight booking status",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Already booked",
                        "Planning to book soon",
                        "Not booked yet",
                        "Not flying",
                    ],
                },
                {
                    "title": "Optional arrival details (date, approx. time, flight number)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Optional departure details (date, approx. time, flight number)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Would you like us to consider you for a shared transfer (e.g. private van) from the airport area to Izki?",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Yes, please",
                        "Maybe / depends on timing",
                        "No, we will arrange our own transfer",
                        "Not applicable",
                    ],
                },
                {"id": "en_notes", "title": "Dietary needs & notes", "type": "SECTION"},
                {
                    "title": "Dietary requirements or allergies",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Anything else we should know",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Best email and/or phone number for wedding updates",
                    "required": True,
                    "type": "TEXT",
                },
                {"id": "en_decline", "title": "If you cannot attend", "type": "SECTION"},
                {
                    "title": "Optional message for us",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
            ],
        },
        {
            "code": "it",
            "name": "Italiano",
            "title": "Matrimonio 2027 – Conferma Definitiva – Italiano",
            "description": (
                "Cari amici,\n\n"
                "Grazie per la vostra precedente risposta. Possiamo ora confermare la location: "
                "Eco-resort Izki, nei Carpazi (Transcarpazia), in Ucraina. La festa si svolge "
                "da venerdì 14 a lunedì 17 maggio 2027 (matrimonio sabato 15 maggio).\n\n"
                f"{DEADLINE_NOTE_IT} I dettagli del volo possono restare indicativi se non avete ancora prenotato.\n\n"
                "Nota sulla privacy: useremo queste informazioni solo per organizzare il matrimonio e "
                "comunicare con voi. Le manterremo riservate e le elimineremo quando non serviranno più."
            ),
            "questions": [
                {"title": "Nome e cognome di chi compila il modulo", "required": True, "type": "TEXT"},
                {
                    "title": "Conferma definitiva: sarete con noi a Izki dal 14 al 17 maggio 2027?",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        {"value": "Sì, parteciperemo", "goToSectionId": "it_party"},
                        {"value": "No, non potremo esserci", "goToSectionId": "it_decline"},
                    ],
                },
                {"id": "it_party", "title": "Il vostro gruppo e il weekend", "type": "SECTION"},
                {
                    "title": "Quante persone in totale, voi compresi?",
                    "required": True,
                    "type": "RADIO",
                    "options": ["1", "2", "3", "4", "5 o più"],
                },
                {
                    "title": "Nomi degli accompagnatori (e età dei bambini al momento del matrimonio, se presenti)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "A quali momenti del weekend pensate di partecipare?",
                    "required": True,
                    "type": "CHECKBOX",
                    "options": [
                        "Venerdì 14 maggio – arrivo / benvenuto",
                        "Sabato 15 maggio – giorno del matrimonio",
                        "Domenica 16 maggio – BBQ ucraino",
                        "Lunedì 17 maggio – partenza",
                        "Non lo sappiamo ancora",
                    ],
                },
                {
                    "title": "Esigenza di alloggio (le notti del 14–16 maggio sono a nostro carico se soggiornate per la festa)",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        "Saremo a Izki per le notti della festa",
                        "Organizzeremo un alloggio per conto nostro nelle vicinanze",
                        "Non lo sappiamo ancora",
                    ],
                },
                {"id": "it_travel", "title": "Viaggio", "type": "SECTION"},
                {
                    "title": "Città e Paese da cui partirete",
                    "required": True,
                    "type": "TEXT",
                },
                {
                    "title": "Mezzo di trasporto principale previsto",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        "Aereo + trasferimento su strada",
                        "Treno + trasferimento su strada",
                        "Auto / mezzi propri",
                        "Altro / non ancora deciso",
                    ],
                },
                {
                    "title": "Aeroporto di arrivo preferito (se volate)",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Budapest (BUD)",
                        "Cracovia (KRK)",
                        "Cluj-Napoca (CLJ)",
                        "Altro",
                        "Non voliamo / non applicabile",
                    ],
                },
                {
                    "title": "Stato della prenotazione del volo",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Già prenotato",
                        "Prenoteremo a breve",
                        "Non ancora prenotato",
                        "Non voliamo",
                    ],
                },
                {
                    "title": "Dettagli di arrivo (opzionale: data, orario indicativo, numero del volo)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Dettagli di partenza (opzionale: data, orario indicativo, numero del volo)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Vorreste essere considerati per un trasferimento condiviso (es. van privato) dall’aeroporto verso Izki?",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Sì, per favore",
                        "Forse / dipende dagli orari",
                        "No, organizzeremo noi il trasferimento",
                        "Non applicabile",
                    ],
                },
                {"id": "it_notes", "title": "Esigenze alimentari e note", "type": "SECTION"},
                {
                    "title": "Esigenze alimentari o allergie",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Altro che dovremmo sapere",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Email e/o telefono migliori per gli aggiornamenti",
                    "required": True,
                    "type": "TEXT",
                },
                {"id": "it_decline", "title": "Se non potrete esserci", "type": "SECTION"},
                {
                    "title": "Messaggio facoltativo per noi",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
            ],
        },
        {
            "code": "uk",
            "name": "Українська",
            "title": "Весілля 2027 – Остаточне підтвердження – Українська",
            "description": (
                "Дорогі друзі,\n\n"
                "Дякуємо за вашу попередню відповідь. Тепер можемо підтвердити локацію: "
                "екокурорт «Ізки» в Карпатах (Закарпаття). Святкування триватиме з п’ятниці "
                "14 до понеділка 17 травня 2027 року (весілля — в суботу 15 травня).\n\n"
                f"{DEADLINE_NOTE_UK}\n\n"
                "Приватність: ми використаємо ці дані лише для організації весілля та зв’язку з вами. "
                "Збережемо їх конфіденційними й видалимо, коли вони більше не знадобляться."
            ),
            "questions": [
                {"title": "Ім’я та прізвище людини, яка заповнює форму", "required": True, "type": "TEXT"},
                {
                    "title": "Остаточне підтвердження: чи будете з нами в Ізках 14–17 травня 2027?",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        {"value": "Так, ми будемо", "goToSectionId": "uk_party"},
                        {"value": "Ні, на жаль не зможемо", "goToSectionId": "uk_decline"},
                    ],
                },
                {"id": "uk_party", "title": "Ваша компанія та програма", "type": "SECTION"},
                {
                    "title": "Скільки гостей загалом, включно з вами?",
                    "required": True,
                    "type": "RADIO",
                    "options": ["1", "2", "3", "4", "5 або більше"],
                },
                {
                    "title": "Імена супровідних гостей (і вік дітей на момент весілля, якщо будуть)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "У яких частинах святкування плануєте бути?",
                    "required": True,
                    "type": "CHECKBOX",
                    "options": [
                        "П’ятниця 14 травня – приїзд / зустріч",
                        "Субота 15 травня – день весілля",
                        "Неділя 16 травня – українське барбекю",
                        "Понеділок 17 травня – від’їзд",
                        "Поки не знаємо",
                    ],
                },
                {
                    "title": "Проживання (ночі з 14 по 16 травня ми організуємо й оплатимо, якщо ви залишаєтесь на святкування)",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        "Будемо жити в Ізках у дні святкування",
                        "Організуємо проживання самостійно поруч",
                        "Поки не знаємо",
                    ],
                },
                {"id": "uk_travel", "title": "Як дістатися", "type": "SECTION"},
                {
                    "title": "З якого міста / регіону ви вирушаєте?",
                    "required": True,
                    "type": "TEXT",
                },
                {
                    "title": "Очікуваний основний спосіб дістатися",
                    "required": True,
                    "type": "RADIO",
                    "options": [
                        "Автомобілем",
                        "Поїзд + авто / трансфер",
                        "Автобус + авто / трансфер",
                        "Інше / поки не вирішили",
                    ],
                },
                {
                    "title": "Орієнтовний час у дорозі або короткі деталі маршруту (за бажанням)",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Чи потрібна допомога з логістикою на місці (наприклад трансфер від вокзалу / орієнтири)?",
                    "required": False,
                    "type": "RADIO",
                    "options": [
                        "Так, будь ласка",
                        "Можливо",
                        "Ні, впораємося самостійно",
                    ],
                },
                {"id": "uk_notes", "title": "Харчування та нотатки", "type": "SECTION"},
                {
                    "title": "Особливості харчування або алергії",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Що ще нам варто знати",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
                {
                    "title": "Найкращий email та/або телефон для оновлень",
                    "required": True,
                    "type": "TEXT",
                },
                {"id": "uk_decline", "title": "Якщо не зможете бути", "type": "SECTION"},
                {
                    "title": "Необов’язкове повідомлення для нас",
                    "required": False,
                    "type": "TEXT",
                    "paragraph": True,
                },
            ],
        },
    ]


# Extend create_google_form builders to support CHECKBOX.
_original_build_form_item = build_form_item


def build_form_item(question, section_ids=None):  # noqa: F811
    if question["type"] == "CHECKBOX":
        return {
            "title": question["title"],
            "questionItem": {
                "question": {
                    "required": question["required"],
                    "choiceQuestion": {
                        "type": "CHECKBOX",
                        "options": [{"value": option} for option in question["options"]],
                        "shuffle": False,
                    },
                }
            },
        }
    return _original_build_form_item(question, section_ids=section_ids)


def build_question_request(question, index):  # noqa: F811
    return {
        "createItem": {
            "item": build_form_item(question),
            "location": {"index": index},
        }
    }


def backup_active_forms(drive, forms_service, folders: dict, stamp: str) -> list[dict]:
    LOCAL_EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    active = load_active_forms()
    manifest_rows = []

    for form in active:
        form_id = form["form_id"]
        print(f"\nBacking up active form [{form['code']}] {form['title']} ({form_id})")
        question_map, meta = build_question_map(forms_service, form_id)
        title = meta.get("info", {}).get("title", form["title"])
        responses = list_all_responses(forms_service, form_id)
        print(f"  Live response count: {len(responses)}")

        # Structure copy (submissions are NOT copied by Drive).
        backup_form = (
            drive.files()
            .copy(
                fileId=form_id,
                body={
                    "name": f"BACKUP – {title} – {stamp}",
                    "parents": [folders["original_backup"]["id"]],
                },
                fields="id,name,webViewLink",
            )
            .execute()
        )
        print(f"  Structure backup form: {backup_form['id']}")

        headers, rows = flatten_responses(question_map, responses)
        csv_name = f"responses_{form['code']}_{stamp}.csv"
        csv_path = LOCAL_EXPORT_DIR / csv_name
        write_csv(csv_path, headers, rows)
        sheet = upload_csv_as_sheet(
            drive,
            csv_path,
            f"Responses BACKUP – {title} – {stamp}",
            folders["response_backups"]["id"],
        )
        csv_upload = upload_file(
            drive,
            csv_path,
            csv_name,
            folders["response_backups"]["id"],
            "text/csv",
        )

        if len(rows) != len(responses):
            raise RuntimeError(
                f"Response count mismatch for {form_id}: api={len(responses)} csv_rows={len(rows)}"
            )

        manifest_rows.append(
            {
                "language": form["code"],
                "original_form_name": title,
                "original_form_id": form_id,
                "original_view_url": form["url"],
                "original_edit_url": f"https://docs.google.com/forms/d/{form_id}/edit",
                "backup_form_id": backup_form["id"],
                "backup_form_url": backup_form.get("webViewLink", ""),
                "original_linked_spreadsheet": "",
                "response_sheet_id": sheet["id"],
                "response_sheet_url": sheet.get("webViewLink", ""),
                "response_csv_drive_id": csv_upload["id"],
                "response_csv_drive_url": csv_upload.get("webViewLink", ""),
                "response_csv_local": str(csv_path.relative_to(ROOT)),
                "response_count": len(responses),
                "backup_date": stamp,
                "limitations": (
                    "Drive form copy includes structure only, not submissions. "
                    "Responses exported separately via Forms Responses API to Sheet+CSV. "
                    "No linked spreadsheet ID was stored in the project; blank if none discovered."
                ),
            }
        )
    return manifest_rows


def create_final_forms(drive, forms_service, folder_id: str) -> list[dict]:
    created = []
    for form_data in final_form_definitions():
        print(f"\nCreating final RSVP form [{form_data['code']}] {form_data['title']}")
        info = create_form(forms_service, form_data)
        # Forms API title != Drive filename; rename so Drive does not keep "Untitled form".
        drive.files().update(
            fileId=info["form_id"],
            body={"name": form_data["title"]},
            fields="id,name",
        ).execute()
        move_file_to_folder(drive, info["form_id"], folder_id)
        created.append(info)
        print(f"  Published: {info['url']}")
        print(f"  Edit: {info['edit_url']}")
    return created


def read_csv_dicts(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _write_rows_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def create_master_tracker(sheets_service, drive, folder_id: str, registry: dict) -> dict:
    """
    Build the master tracker without requiring the Sheets API to be enabled.

    Creates a Drive subfolder and five Google Sheets (via CSV conversion), one per tab.
    """
    del sheets_service  # Optional; Drive conversion avoids Sheets API enablement.
    stamp = registry.get("created_at_utc", datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    tracker_folder = ensure_drive_folder(
        drive, "Wedding 2027 – Master Guest Tracker", parent_id=folder_id
    )

    preliminary = read_csv_dicts(PRIVATE_DATA / "reports" / "guest_list_reconciled.csv")
    status_rows = read_csv_dicts(PRIVATE_DATA / "reports" / "all_invitee_status.csv")

    prelim_headers = [
        "source_type",
        "form_code",
        "form_name",
        "response_id",
        "submitted_local",
        "guest_role",
        "guest_name",
        "respondent_name",
        "attendance_raw",
        "attendance_bool",
        "guest_count_num",
        "contact",
        "notes",
        "match_review_flag",
    ]
    prelim_rows: list[list[str]] = []
    for row in preliminary:
        prelim_rows.append(
            [
                "google_form",
                row.get("form_code", ""),
                row.get("form_name", ""),
                row.get("response_id", ""),
                row.get("submitted_local", ""),
                row.get("guest_role", ""),
                row.get("guest_name", ""),
                row.get("respondent_name", ""),
                row.get("attendance_raw", ""),
                row.get("attendance_bool", ""),
                row.get("guest_count_num", ""),
                row.get("contact", ""),
                row.get("notes", ""),
                "manual_review_if_duplicate_names",
            ]
        )
    for row in status_rows:
        status = row.get("response_status", "")
        if status not in {"accepted_by_message", "declined_by_message"}:
            continue
        prelim_rows.append(
            [
                "message_status",
                "",
                status,
                "",
                "",
                "invitee",
                row.get("invitee_name", ""),
                "",
                status,
                "yes" if status == "accepted_by_message" else "no",
                "",
                row.get("contact_details", ""),
                "From private_data accepted/declined invitee lists via status report",
                "do_not_auto_merge",
            ]
        )

    overview_headers = [
        "invitee_group",
        "invitee_name",
        "preliminary_status",
        "final_status",
        "counted_present",
        "accompanying_guests",
        "accommodation",
        "travel_status",
        "preferred_airport",
        "transfer_needed",
        "flight_booking_status",
        "match_notes",
    ]
    overview_rows = [
        [
            row.get("invitee_group", ""),
            row.get("invitee_name", ""),
            row.get("response_status", ""),
            "",
            row.get("counted_present", ""),
            "",
            "",
            "",
            "",
            "",
            "",
            "Final RSVP columns intentionally blank until new forms receive responses",
        ]
        for row in status_rows
    ]

    final_headers = [
        "source_language",
        "response_id",
        "submitted_at",
        "respondent_name",
        "attendance",
        "guest_count",
        "accompanying_guests",
        "weekend_parts",
        "accommodation",
        "departure_city_country",
        "travel_method",
        "preferred_airport",
        "flight_booking_status",
        "arrival_details",
        "departure_details",
        "shared_transfer",
        "dietary",
        "notes",
        "contact",
    ]
    transfer_headers = [
        "airport",
        "arrival_date",
        "arrival_time",
        "flight_number",
        "passenger_count",
        "departure_date_time",
        "transfer_status",
        "source_response_id",
        "notes",
    ]

    registry_headers = [
        "category",
        "language",
        "name",
        "form_id",
        "view_or_file_url",
        "edit_url",
        "notes",
    ]
    registry_rows: list[list[str]] = []
    for row in registry.get("original_form_backups", []):
        registry_rows.append(
            [
                "original_active_form",
                row["language"],
                row["original_form_name"],
                row["original_form_id"],
                row["original_view_url"],
                row["original_edit_url"],
                f"response_count={row['response_count']}",
            ]
        )
        registry_rows.append(
            [
                "structure_backup_form",
                row["language"],
                f"BACKUP – {row['original_form_name']}",
                row["backup_form_id"],
                row["backup_form_url"],
                f"https://docs.google.com/forms/d/{row['backup_form_id']}/edit",
                row["limitations"],
            ]
        )
        registry_rows.append(
            [
                "response_backup_sheet",
                row["language"],
                "Responses BACKUP sheet",
                row["response_sheet_id"],
                row["response_sheet_url"],
                "",
                f"csv={row['response_csv_local']}",
            ]
        )
    for form in registry.get("final_rsvp_forms", []):
        registry_rows.append(
            [
                "final_rsvp_form",
                form["code"],
                form["title"],
                form["form_id"],
                form["url"],
                form["edit_url"],
                "Not linked on website yet",
            ]
        )
    private_backup = registry.get("private_data_backup", {})
    if private_backup:
        registry_rows.append(
            [
                "private_data_snapshot",
                "",
                "private_data zip backup",
                private_backup.get("drive_file_id", ""),
                private_backup.get("drive_url", ""),
                "",
                private_backup.get("local_zip", ""),
            ]
        )

    tab_specs = [
        ("01 Preliminary RSVPs", prelim_headers, prelim_rows),
        ("02 Final RSVPs", final_headers, []),
        ("03 Guest Overview", overview_headers, overview_rows),
        ("04 Airport Transfers", transfer_headers, []),
        ("05 Form Registry", registry_headers, registry_rows),
    ]

    local_dir = LOCAL_EXPORT_DIR / f"master_tracker_{stamp}"
    local_dir.mkdir(parents=True, exist_ok=True)
    tabs = []
    for name, headers, rows in tab_specs:
        csv_path = local_dir / f"{name}.csv"
        _write_rows_csv(csv_path, headers, rows)
        sheet = upload_csv_as_sheet(drive, csv_path, name, tracker_folder["id"])
        tabs.append(
            {
                "name": name,
                "sheet_id": sheet["id"],
                "sheet_url": sheet.get("webViewLink", ""),
                "local_csv": str(csv_path.relative_to(ROOT)),
            }
        )
        print(f"  Tracker tab uploaded: {name}")

    return {
        "title": "Wedding 2027 – Master Guest Tracker",
        "folder_id": tracker_folder["id"],
        "folder_url": tracker_folder.get("webViewLink", ""),
        "spreadsheet_url": tracker_folder.get("webViewLink", ""),
        "tabs": tabs,
        "implementation_note": (
            "Created as five Google Sheets in one Drive folder because the Sheets API "
            "was not enabled on the Cloud project. Tabs are not a single multi-sheet workbook."
        ),
    }


def write_manifest(registry: dict, stamp: str) -> Path:
    LOCAL_EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = LOCAL_EXPORT_DIR / f"backup_manifest_{stamp}.json"
    path.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    REGISTRY_FILE.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backup preliminary RSVPs and create final forms/tracker.")
    parser.add_argument(
        "--phase",
        choices=["all", "backup", "forms", "tracker"],
        default="all",
        help="Run a subset of the workflow. Default: all.",
    )
    return parser.parse_args()


def main() -> None:
    configure_stdout()
    args = parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    print(f"Starting guest-management setup at {stamp}")
    print("Safety: original forms, website RSVP links, and form_links.json will not be modified.")

    creds = get_credentials()
    drive = build("drive", "v3", credentials=creds)
    forms_service = build("forms", "v1", credentials=creds)
    sheets_service = build("sheets", "v4", credentials=creds)

    folders = setup_folder_tree(drive)
    print(f"\nDrive root folder: {folders['root'].get('webViewLink')}")

    registry = {
        "created_at_utc": stamp,
        "drive_folders": {
            key: {
                "id": value["id"],
                "name": value.get("name", ""),
                "url": value.get("webViewLink", ""),
            }
            for key, value in folders.items()
        },
        "original_form_backups": [],
        "private_data_backup": {},
        "final_rsvp_forms": [],
        "master_tracker": {},
        "notes": [
            "Website index.html and form_links.json were not changed.",
            "New final form URLs must not be published until explicit approval.",
            "Guest response exports remain under private_data/ and Drive Guest Management folders.",
        ],
    }

    if args.phase in {"all", "backup"}:
        registry["private_data_backup"] = backup_private_data(
            drive, folders["response_backups"]["id"], stamp
        )
        print(
            "Private data snapshot uploaded:",
            registry["private_data_backup"].get("drive_url")
            or registry["private_data_backup"].get("local_zip"),
        )
        registry["original_form_backups"] = backup_active_forms(
            drive, forms_service, folders, stamp
        )

    if args.phase in {"all", "forms"}:
        registry["final_rsvp_forms"] = create_final_forms(
            drive, forms_service, folders["final_forms"]["id"]
        )

    if args.phase in {"all", "tracker"}:
        # If running tracker-only, load prior registry if present.
        if args.phase == "tracker" and REGISTRY_FILE.exists():
            prior = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
            registry["original_form_backups"] = prior.get("original_form_backups", [])
            registry["final_rsvp_forms"] = prior.get("final_rsvp_forms", [])
            registry["private_data_backup"] = prior.get("private_data_backup", {})
            registry["drive_folders"] = prior.get("drive_folders", registry["drive_folders"])
        registry["master_tracker"] = create_master_tracker(
            sheets_service, drive, folders["root"]["id"], registry
        )
        print("Master tracker:", registry["master_tracker"].get("spreadsheet_url"))

    manifest_path = write_manifest(registry, stamp)
    print(f"\nWrote registry/manifest to {manifest_path} and {REGISTRY_FILE}")
    print("\n=== SUMMARY (no website changes) ===")
    print("Drive folder:", folders["root"].get("webViewLink"))
    for row in registry.get("original_form_backups", []):
        print(
            f"Original {row['language']}: {row['response_count']} responses; "
            f"backup form {row['backup_form_id']}"
        )
    for form in registry.get("final_rsvp_forms", []):
        print(f"Final {form['code']}: {form['url']}")
    if registry.get("master_tracker"):
        print("Tracker:", registry["master_tracker"].get("spreadsheet_url"))


if __name__ == "__main__":
    main()
