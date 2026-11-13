"""Infer expected-guest gender, children, and age-range counts for wedding planning.

Builds a unique expected-attendee list from affirmative RSVP rows plus
message acceptances, then classifies:

- invitee_group: master list / aliases / status invitee_group first;
  otherwise Ukrainian form or Cyrillic name -> ukrainian;
  English/Italian form or Latin-only name -> international
- inferred_gender: given-name dictionaries plus morphological heuristics
- is_child: explicit age under 18, or the word "дитина"
- age_range: from private planning age-range lists when matched; RSVP ages
  under 18 map to 0-18; a sole accompanying +1 inherits the respondent's range
- optional private overrides for invitee_group and/or age_range

Writes a private CSV under private_data/reports/ and prints summary matrices.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import re
from collections import defaultdict
from pathlib import Path

from check_ukr_invitees import load_message_names, normalize_name, split_aliases

ROOT = Path(__file__).resolve().parent
DEFAULT_GUEST_CSV = ROOT / "private_data/reports/guest_list_reconciled.csv"
DEFAULT_STATUS_CSV = ROOT / "private_data/reports/all_invitee_status.csv"
DEFAULT_ACCEPTED_FILE = ROOT / "private_data/accepted_invitees.txt"
DEFAULT_UKR_LIST = ROOT / "private_data/ukr_invitees.txt"
DEFAULT_EN_LIST = ROOT / "private_data/en_it_invitees.txt"
DEFAULT_UKR_ALIASES = ROOT / "private_data/ukr_invitee_aliases.csv"
DEFAULT_EN_ALIASES = ROOT / "private_data/en_it_invitee_aliases.csv"
DEFAULT_UKR_AGES = ROOT / "private_data/ukr_invitee_age_ranges.csv"
DEFAULT_EN_AGES = ROOT / "private_data/en_it_invitee_age_ranges.csv"
DEFAULT_OVERRIDES = ROOT / "private_data/guest_demographics_overrides.csv"
DEFAULT_OUTPUT_CSV = ROOT / "private_data/reports/guest_demographics.csv"

AGE_RANGE_ORDER = ["0-18", "18-35", "35-45", "45-60", "60+", "unknown"]

AGE_PATTERNS = [
    re.compile(r"(\d+)\s*(?:р|р\.|роки|років|року)\b", re.I),
    re.compile(r"\((\d+)\s*р\.?\)", re.I),
    re.compile(r"(?:вік|age)\s*[-:]?\s*(\d+)", re.I),
    re.compile(r"[-–]\s*(\d+)\s*(?:р|роки|років)?\b", re.I),
]
CHILD_WORD = re.compile(r"\bдитина\b", re.I)
BARE_AGE = re.compile(r"\b(\d{1,2})\s*$")
PATRONYMIC = re.compile(r"(ович|йович|івна|ївна|евна|ична|ічна)$", re.I)
CYRILLIC = re.compile(r"[А-Яа-яЁёІіЇїЄєҐґ]")
SKIP_TOKENS = {"de", "di", "da", "del", "della", "van", "von"}

# Known form/message duplicates that normalize differently.
MANUAL_MERGE_KEYS = {
    "ali amr farouk aboulamaim": "ali amaim",
}

# Extra planning-list aliases used only for age-range matching.
AGE_MATCH_ALIASES = {
    "tolo etxaniz ramis": "tolo extaniz ramis",
    "ali amaim": "ali amr farouk aboulamaim",
    "адріана кузь": "андріана кузь",
    "роман листван": "роман листвин",
    "karina luhanska": "каріна луганська",
    "katerina sur": "катерина сур",
    "анна самотовка": "ганна самотовка",
    "олеся": "олеся побережник",
    "бурко наталія": "наталія бурко",
    "бурко володимир": "володимир бурко",
    "барінова марина": "марина барінова",
    "бреславська ірина": "ірина бреславська",
    "козій ольга": "ольга козій",
    "свирида оксана": "оксана свирида",
    "свирида степан": "степан свирида",
    "roberta rombolà": "roberta rombola",
    "anna-lovisa ahlin": "anna lovisa ahlin",
    "francesca mastragostino boscotrecase": "francesca mastragostino",
}

FEMALE_GIVEN = {
    "надія",
    "надя",
    "марія",
    "адріана",
    "андріана",
    "олеся",
    "дана",
    "марго",
    "вєра",
    "віра",
    "ірина",
    "анна",
    "ганна",
    "вікторія",
    "уляна",
    "софія",
    "петрунелія",
    "катерина",
    "катя",
    "тетяна",
    "аліна",
    "оксана",
    "ольга",
    "галина",
    "наталія",
    "наталка",
    "юлія",
    "марта",
    "кароліна",
    "валентина",
    "світлана",
    "вероніка",
    "діана",
    "мілана",
    "олена",
    "ярина",
    "зоряна",
    "богдана",
    "роксолана",
    "соломія",
    "мирослава",
    "владислава",
    "ілона",
    "євгенія",
    "алла",
    "лілія",
    "ліля",
    "тамара",
    "ніна",
    "поліна",
    "марина",
    "ангеліна",
    "марʼяна",
    "мар'яна",
    "маріанна",
    "ксенія",
    "анастасія",
    "єлизавета",
    "христина",
    "леся",
    "любов",
    "люба",
    "дар'я",
    "дарʼя",
    "дарія",
    "злата",
    "сніжана",
    "іванна",
    "каріна",
    "paloma",
    "francesca",
    "gaia",
    "arianna",
    "alessandra",
    "stefania",
    "andreea",
    "sofia",
    "chiara",
    "giulia",
    "lucia",
    "elena",
    "anna",
    "maria",
    "martina",
    "valentina",
    "federica",
    "silvia",
    "paola",
    "laura",
    "sara",
    "elisa",
    "alessia",
    "beatrice",
    "camilla",
    "giorgia",
    "irene",
    "marta",
    "carla",
    "rosa",
    "angela",
    "antonella",
    "cristina",
    "daniela",
    "monica",
    "simona",
    "katerina",
    "katarina",
    "karina",
    "patrizia",
    "rosanna",
    "roberta",
    "raffaella",
    "raffella",
    "dania",
    "claudia",
    "federica",
    "gigliola",
    "alicia",
    "lovisa",
}

MALE_GIVEN = {
    "павло",
    "володимир",
    "назар",
    "олег",
    "віктор",
    "віталій",
    "сергій",
    "михайло",
    "емануель",
    "степан",
    "тадей",
    "євстахій",
    "костя",
    "костянтин",
    "богдан",
    "ігор",
    "євген",
    "феодосій",
    "андрій",
    "денис",
    "микола",
    "олександр",
    "марʼян",
    "мар'ян",
    "роман",
    "тарас",
    "юрій",
    "іван",
    "петро",
    "дмитро",
    "олексій",
    "василь",
    "григорій",
    "максим",
    "артем",
    "борис",
    "ярослав",
    "мирослав",
    "федір",
    "федор",
    "євгеній",
    "станіслав",
    "владислав",
    "руслан",
    "вадим",
    "ілля",
    "тимур",
    "данило",
    "семен",
    "матвій",
    "орест",
    "остап",
    "кирило",
    "марко",
    "ярема",
    "саша",
    "tolo",
    "andrea",
    "akash",
    "enrico",
    "edoardo",
    "alberto",
    "michele",
    "paolo",
    "fabio",
    "alessandro",
    "alessio",
    "ali",
    "daniele",
    "davide",
    "matteo",
    "mattia",
    "eugenio",
    "marc",
    "sebastiano",
    "luca",
    "giovanni",
    "francesco",
    "lorenzo",
    "luigi",
    "antonio",
    "giuseppe",
    "roberto",
    "stefano",
    "simone",
    "nicola",
    "pietro",
    "carlo",
    "mario",
    "filippo",
    "emanuele",
    "marco",
    "federico",
}


def name_signature(value: str) -> str:
    return " ".join(sorted(normalize_name(value).split()))


def strip_noise(name: str) -> str:
    value = re.sub(r"\(.*?\)", " ", name)
    value = CHILD_WORD.sub(" ", value)
    for pattern in AGE_PATTERNS:
        value = pattern.sub(" ", value)
    value = BARE_AGE.sub(" ", value)
    value = re.sub(r"[-–]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def extract_age(raw: str) -> int | None:
    for pattern in AGE_PATTERNS:
        match = pattern.search(raw)
        if match:
            return int(match.group(1))
    match = BARE_AGE.search(raw.strip())
    return int(match.group(1)) if match else None


def is_child(raw: str, age: int | None) -> bool:
    return bool(CHILD_WORD.search(raw)) or (age is not None and age < 18)


def age_to_range(age: int | None) -> str | None:
    if age is None:
        return None
    if age < 18:
        return "0-18"
    if age < 35:
        return "18-35"
    if age < 45:
        return "35-45"
    if age < 60:
        return "45-60"
    return "60+"


def tokens(clean_name: str) -> list[str]:
    return [part for part in re.split(r"\s+", clean_name) if part and part.lower() not in SKIP_TOKENS]


def pick_given(clean_name: str) -> str:
    parts = tokens(clean_name)
    if not parts:
        return ""
    lowered = [part.lower().replace("ʼ", "'") for part in parts]
    known = [part for part in lowered if part in FEMALE_GIVEN or part in MALE_GIVEN]
    if known:
        for part in reversed(lowered):
            if part in known:
                return part
    if len(parts) == 1:
        return lowered[0]
    candidates = [part for part in lowered if not PATRONYMIC.search(part)] or lowered
    if len(candidates) >= 2:
        first, second = candidates[0], candidates[1]
        feminine_endings = ("а", "я", "ія", "ия", "на", "ла", "ра", "са", "та", "ва", "ка")
        if second.endswith(feminine_endings) and not first.endswith(("а", "я", "ія", "ия")):
            return second
        if first.endswith(("а", "я", "ія", "ия")) and not second.endswith(("а", "я", "ія", "ия")):
            return first
        return second
    return candidates[0]


def infer_gender(raw: str) -> tuple[str, str, str]:
    clean = strip_noise(raw)
    given = pick_given(clean)
    if not given:
        return "unknown", given, clean
    if given in FEMALE_GIVEN and given not in MALE_GIVEN:
        return "female", given, clean
    if given in MALE_GIVEN and given not in FEMALE_GIVEN:
        return "male", given, clean
    if given.endswith(("івна", "ївна", "евна", "ична", "ічна")):
        return "female", given, clean
    if given.endswith(("ович", "йович")):
        return "male", given, clean
    if re.search(r"[ая]$", given):
        return "female", given, clean
    if given.endswith(("ий", "ій", "о", "io", "ardo", "ano", "ino", "ello")):
        return "male", given, clean
    if given.endswith(("a", "ia", "ina", "ella", "etta", "ie", "ine")):
        return "female", given, clean
    return "unknown", given, clean


def load_name_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def load_aliases(path: Path) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = defaultdict(list)
    if not path.exists():
        return mapping
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            invitee_name = (row.get("invitee_name") or "").strip()
            aliases = split_aliases(row.get("aliases", ""))
            if invitee_name and aliases:
                mapping[invitee_name].extend(aliases)
    return mapping


def index_variant(index: dict[str, str], variant: str, group: str) -> None:
    cleaned = strip_noise(variant)
    if not cleaned:
        return
    index[normalize_name(cleaned)] = group
    index[name_signature(cleaned)] = group


def build_group_index(
    ukr_list: Path,
    en_list: Path,
    ukr_aliases: Path,
    en_aliases: Path,
    status_csv: Path,
) -> dict[str, str]:
    index: dict[str, str] = {}
    for path, alias_path, group in [
        (ukr_list, ukr_aliases, "ukrainian"),
        (en_list, en_aliases, "international"),
    ]:
        aliases = load_aliases(alias_path)
        for name in load_name_list(path):
            index_variant(index, name, group)
            for alias in aliases.get(name, []):
                index_variant(index, alias, group)

    if status_csv.exists():
        with status_csv.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                name = (row.get("invitee_name") or "").strip()
                group = (row.get("invitee_group") or "").strip()
                if not name or not group:
                    continue
                index_variant(index, name, group)
                for alias in split_aliases(row.get("aliases", "")):
                    index_variant(index, alias, group)
    return index


def classify_group(raw: str, form_code: str, group_index: dict[str, str]) -> str:
    cleaned = strip_noise(raw)
    key = normalize_name(cleaned)
    signature = name_signature(cleaned)
    if key in group_index:
        return group_index[key]
    if signature in group_index:
        return group_index[signature]
    if CYRILLIC.search(raw) or form_code == "uk":
        return "ukrainian"
    if form_code in {"en", "it"}:
        return "international"
    return "ukrainian" if CYRILLIC.search(raw) else "international"


def is_affirmative(value: str) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes"}


def canonical_key(raw: str) -> str:
    key = normalize_name(strip_noise(raw))
    return MANUAL_MERGE_KEYS.get(key, key)


def load_age_range_entries(*paths: Path) -> list[dict]:
    entries: list[dict] = []
    for path in paths:
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                name = (row.get("invitee_name") or "").strip()
                age_range = (row.get("age_range") or "").strip()
                if not name or not age_range:
                    continue
                cleaned = strip_noise(name)
                entries.append(
                    {
                        "invitee_name": name,
                        "age_range": age_range,
                        "norm": normalize_name(cleaned),
                        "signature": name_signature(cleaned),
                        "used": False,
                    }
                )
    return entries


def match_score(guest_norm: str, guest_sig: str, entry: dict) -> float:
    if not guest_norm or entry["used"]:
        return 0.0
    alias_target = AGE_MATCH_ALIASES.get(guest_norm)
    if guest_norm == entry["norm"] or alias_target == entry["norm"]:
        return 1.0
    if guest_sig and guest_sig == entry["signature"]:
        return 0.98
    if alias_target and name_signature(alias_target) == entry["signature"]:
        return 0.97
    # Single-token planning names (Gaia, Alessandra) vs fuller guest names.
    guest_tokens = set(guest_norm.split())
    entry_tokens = set(entry["norm"].split())
    if entry_tokens and entry_tokens.issubset(guest_tokens):
        return 0.92
    if guest_tokens and guest_tokens.issubset(entry_tokens) and len(guest_tokens) >= 2:
        return 0.9
    fuzzy = difflib.SequenceMatcher(None, guest_norm, entry["norm"]).ratio()
    if fuzzy >= 0.88:
        return fuzzy
    return 0.0


def assign_age_ranges(rows: list[dict], age_entries: list[dict]) -> None:
    scored: list[tuple[float, int, int]] = []
    for row_index, row in enumerate(rows):
        guest_norm = normalize_name(row["clean_name"])
        guest_sig = name_signature(row["clean_name"])
        for entry_index, entry in enumerate(age_entries):
            score = match_score(guest_norm, guest_sig, entry)
            if score > 0:
                scored.append((score, row_index, entry_index))

    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    assigned_rows: set[int] = set()
    for score, row_index, entry_index in scored:
        if row_index in assigned_rows:
            continue
        entry = age_entries[entry_index]
        if entry["used"]:
            continue
        row = rows[row_index]
        row["age_range"] = entry["age_range"]
        row["age_range_source"] = f"list:{entry['invitee_name']}"
        if entry["age_range"] == "0-18":
            row["is_child"] = "yes"
        entry["used"] = True
        assigned_rows.add(row_index)

    for row in rows:
        if row.get("age_range"):
            continue
        from_rsvp = age_to_range(int(row["age_years"]) if row.get("age_years") else None)
        if from_rsvp:
            row["age_range"] = from_rsvp
            row["age_range_source"] = "rsvp_age"
            if from_rsvp == "0-18":
                row["is_child"] = "yes"


def load_overrides(path: Path) -> list[dict]:
    if not path.exists():
        return []
    overrides = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            name = (row.get("guest_name") or "").strip()
            if not name:
                continue
            overrides.append(
                {
                    "guest_name": name,
                    "norm": normalize_name(strip_noise(name)),
                    "signature": name_signature(strip_noise(name)),
                    "invitee_group": (row.get("invitee_group") or "").strip(),
                    "age_range": (row.get("age_range") or "").strip(),
                    "notes": (row.get("notes") or "").strip(),
                }
            )
    return overrides


def apply_overrides(rows: list[dict], overrides: list[dict]) -> None:
    for override in overrides:
        matched = None
        for row in rows:
            row_norm = normalize_name(row["clean_name"])
            row_sig = name_signature(row["clean_name"])
            if row_norm == override["norm"] or (override["signature"] and row_sig == override["signature"]):
                matched = row
                break
            if override["norm"] and set(override["norm"].split()).issubset(set(row_norm.split())):
                matched = row
                break
        if matched is None:
            continue
        if override["invitee_group"] in {"ukrainian", "international"}:
            matched["invitee_group"] = override["invitee_group"]
        if override["age_range"]:
            matched["age_range"] = override["age_range"]
            matched["age_range_source"] = f"override:{override['guest_name']}"
            if override["age_range"] == "0-18":
                matched["is_child"] = "yes"


def inherit_sole_plus_one_age_ranges(rows: list[dict], people_meta: list[dict]) -> None:
    by_key = {canonical_key(person["raw"]): person for person in people_meta}
    response_groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        meta = by_key.get(canonical_key(row["guest_name"]))
        if not meta:
            continue
        response_id = meta.get("response_id", "")
        if response_id and meta.get("source") == "form":
            response_groups[response_id].append(row)

    row_by_name = {canonical_key(row["guest_name"]): row for row in rows}
    for group_rows in response_groups.values():
        respondents = [row for row in group_rows if row.get("guest_role") == "respondent"]
        accompanying = [row for row in group_rows if row.get("guest_role") == "accompanying"]
        if len(respondents) != 1 or len(accompanying) != 1:
            continue
        respondent = respondents[0]
        plus_one = accompanying[0]
        if plus_one.get("age_range"):
            continue
        if not respondent.get("age_range"):
            continue
        plus_one["age_range"] = respondent["age_range"]
        plus_one["age_range_source"] = f"inherited_from:{respondent['guest_name']}"

    # Also inherit for message-accepted people? No response grouping.
    _ = row_by_name


def collect_expected_guests(
    guest_csv: Path,
    accepted_file: Path,
) -> list[dict]:
    unique: dict[str, dict] = {}

    def add_person(raw: str, meta: dict) -> None:
        cleaned = strip_noise(raw)
        key = canonical_key(raw)
        if not key:
            return
        if key in unique:
            if unique[key]["source"] == "message" and meta["source"] == "form":
                unique[key] = {**meta, "raw": raw, "clean_name": cleaned}
            return
        unique[key] = {**meta, "raw": raw, "clean_name": cleaned}

    with guest_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if not is_affirmative(row.get("attendance_bool", "")):
                continue
            raw = (row.get("guest_name") or "").strip()
            if raw:
                add_person(
                    raw,
                    {
                        "form_code": (row.get("form_code") or "").strip(),
                        "guest_role": (row.get("guest_role") or "").strip(),
                        "source": "form",
                        "response_id": (row.get("response_id") or "").strip(),
                        "respondent_name": (row.get("respondent_name") or "").strip(),
                    },
                )

    for name in load_message_names(str(accepted_file) if accepted_file.exists() else None):
        add_person(
            name,
            {
                "form_code": "message",
                "guest_role": "accepted_by_message",
                "source": "message",
                "response_id": "",
                "respondent_name": "",
            },
        )

    return list(unique.values())


def classify_people(people: list[dict], group_index: dict[str, str]) -> list[dict]:
    results = []
    for person in people:
        raw = person["raw"]
        age = extract_age(raw)
        child = is_child(raw, age)
        gender, given, clean = infer_gender(raw)
        group = classify_group(raw, person.get("form_code", ""), group_index)
        results.append(
            {
                "guest_name": raw,
                "clean_name": clean,
                "invitee_group": group,
                "inferred_gender": gender,
                "given_name_used": given,
                "is_child": "yes" if child else "no",
                "age_years": "" if age is None else str(age),
                "age_range": "",
                "age_range_source": "",
                "source": person.get("source", ""),
                "form_code": person.get("form_code", ""),
                "guest_role": person.get("guest_role", ""),
                "response_id": person.get("response_id", ""),
            }
        )
    return results


def bucket(rows: list[dict]) -> dict[str, int]:
    children = [row for row in rows if row["is_child"] == "yes"]
    return {
        "total": len(rows),
        "male": sum(1 for row in rows if row["inferred_gender"] == "male"),
        "female": sum(1 for row in rows if row["inferred_gender"] == "female"),
        "unknown_gender": sum(1 for row in rows if row["inferred_gender"] == "unknown"),
        "children": len(children),
        "boys": sum(1 for row in children if row["inferred_gender"] == "male"),
        "girls": sum(1 for row in children if row["inferred_gender"] == "female"),
        "adults": len(rows) - len(children),
        "with_age_range": sum(1 for row in rows if row.get("age_range")),
        "missing_age_range": sum(1 for row in rows if not row.get("age_range")),
    }


def print_summary(rows: list[dict]) -> None:
    ukrainian = [row for row in rows if row["invitee_group"] == "ukrainian"]
    international = [row for row in rows if row["invitee_group"] == "international"]

    print("\nExpected guest demographics")
    print("GROUP            TOTAL  MALE  FEMALE  CHILDREN  BOYS  GIRLS  ADULTS  AGE_KNOWN  AGE_UNKNOWN")
    for label, subset in [
        ("Ukrainian", ukrainian),
        ("International", international),
        ("TOTAL", rows),
    ]:
        stats = bucket(subset)
        print(
            f"{label:<16}{stats['total']:>5}{stats['male']:>6}{stats['female']:>8}"
            f"{stats['children']:>10}{stats['boys']:>6}{stats['girls']:>7}{stats['adults']:>8}"
            f"{stats['with_age_range']:>11}{stats['missing_age_range']:>12}"
        )

    print("\nAge-range matrix (matched/inferred only shown in ranges; unknown kept separate)")
    print(
        f"{'GROUP':<16}{'AGE':<8}{'TOTAL':>6}{'MALE':>7}{'FEMALE':>8}"
        f"{'CHILDREN':>10}{'BOYS':>6}{'GIRLS':>7}"
    )
    for group_label, subset in [
        ("Ukrainian", ukrainian),
        ("International", international),
    ]:
        for age_range in AGE_RANGE_ORDER:
            if age_range == "unknown":
                age_rows = [row for row in subset if not row.get("age_range")]
            else:
                age_rows = [row for row in subset if row.get("age_range") == age_range]
            if not age_rows:
                continue
            stats = bucket(age_rows)
            print(
                f"{group_label:<16}{age_range:<8}{stats['total']:>6}{stats['male']:>7}{stats['female']:>8}"
                f"{stats['children']:>10}{stats['boys']:>6}{stats['girls']:>7}"
            )

    unknowns = [row for row in rows if row["inferred_gender"] == "unknown"]
    if unknowns:
        print("\nUnknown gender inferences:")
        for row in unknowns:
            print(f"- {row['guest_name']} ({row['invitee_group']})")

    missing_ages = [row for row in rows if not row.get("age_range")]
    if missing_ages:
        print("\nNo age range matched:")
        for row in sorted(missing_ages, key=lambda item: (item["invitee_group"], item["guest_name"].lower())):
            print(f"- [{row['invitee_group']}] {row['guest_name']} | {row['inferred_gender']} | {row['guest_role']}")

    children = [row for row in rows if row["is_child"] == "yes"]
    if children:
        print("\nChildren:")
        for row in sorted(children, key=lambda item: (item["age_years"] or "99", item["guest_name"])):
            age = row["age_years"] or "?"
            print(
                f"- [{row['invitee_group']}] {row['guest_name']} | {row['inferred_gender']} "
                f"| age={age} | range={row.get('age_range') or '?'} | {row.get('age_range_source') or ''}"
            )


def write_output(rows: list[dict], output_csv: Path) -> None:
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "guest_name",
        "clean_name",
        "invitee_group",
        "inferred_gender",
        "given_name_used",
        "is_child",
        "age_years",
        "age_range",
        "age_range_source",
        "source",
        "form_code",
        "guest_role",
    ]
    ordered = sorted(
        rows,
        key=lambda row: (
            row["invitee_group"],
            row.get("age_range") or "zz",
            row["inferred_gender"],
            row["guest_name"].lower(),
        ),
    )
    with output_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(ordered)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Classify expected wedding guests by group, inferred gender, children, and age range."
    )
    parser.add_argument("--guest-csv", default=str(DEFAULT_GUEST_CSV), help="Reconciled RSVP guest CSV.")
    parser.add_argument("--status-csv", default=str(DEFAULT_STATUS_CSV), help="Consolidated invitee status CSV.")
    parser.add_argument("--accepted", default=str(DEFAULT_ACCEPTED_FILE), help="Message-accepted invitee list.")
    parser.add_argument("--ukr-invitees", default=str(DEFAULT_UKR_LIST), help="Ukrainian master list.")
    parser.add_argument("--en-invitees", default=str(DEFAULT_EN_LIST), help="International master list.")
    parser.add_argument("--ukr-aliases", default=str(DEFAULT_UKR_ALIASES), help="Ukrainian alias CSV.")
    parser.add_argument("--en-aliases", default=str(DEFAULT_EN_ALIASES), help="International alias CSV.")
    parser.add_argument("--ukr-ages", default=str(DEFAULT_UKR_AGES), help="Ukrainian age-range CSV.")
    parser.add_argument("--en-ages", default=str(DEFAULT_EN_AGES), help="International age-range CSV.")
    parser.add_argument(
        "--overrides",
        default=str(DEFAULT_OVERRIDES),
        help="Optional guest demographics overrides CSV (group and/or age_range).",
    )
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_CSV), help="Demographics CSV output path.")
    args = parser.parse_args()

    guest_csv = Path(args.guest_csv)
    if not guest_csv.exists():
        raise FileNotFoundError(f"Guest CSV not found: {guest_csv}")

    group_index = build_group_index(
        Path(args.ukr_invitees),
        Path(args.en_invitees),
        Path(args.ukr_aliases),
        Path(args.en_aliases),
        Path(args.status_csv),
    )
    people = collect_expected_guests(guest_csv, Path(args.accepted))
    rows = classify_people(people, group_index)
    age_entries = load_age_range_entries(Path(args.ukr_ages), Path(args.en_ages))
    assign_age_ranges(rows, age_entries)
    inherit_sole_plus_one_age_ranges(rows, people)
    apply_overrides(rows, load_overrides(Path(args.overrides)))
    output_csv = Path(args.output)
    write_output(rows, output_csv)
    print_summary(rows)
    print(f"\nSaved guest demographics to: {output_csv}")


if __name__ == "__main__":
    main()
