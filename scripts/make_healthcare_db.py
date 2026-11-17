"""Generate ``data/healthcare.db``: a small, realistic hospital schema, deterministically.

Same bytes on every run: one fixed seed, every table inserted in primary-key order, and a
final ``VACUUM`` so the page layout does not depend on how the file grew. No network.

Usage:
    python scripts/make_healthcare_db.py [--out data/healthcare.db] [--check]

``--check`` writes to a temporary file instead and prints the SHA-256 of the result, so a
caller can compare it with the committed database.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timedelta

SEED = 20260401
START = date(2024, 7, 1)          # first encounter / appointment day
END = date(2026, 6, 30)           # last one: supports "last quarter" style questions
SPAN = (END - START).days

DDL = """
CREATE TABLE departments (
    department_id    INTEGER PRIMARY KEY,
    department_name  TEXT    NOT NULL,
    building         TEXT    NOT NULL,
    phone_extension  TEXT,
    cost_center      TEXT    NOT NULL
);
CREATE TABLE specialties (
    specialty_id     INTEGER PRIMARY KEY,
    specialty_name   TEXT    NOT NULL,
    service_line     TEXT    NOT NULL
);
CREATE TABLE providers (
    provider_id        INTEGER PRIMARY KEY,
    first_name         TEXT    NOT NULL,
    last_name          TEXT    NOT NULL,
    npi_number         TEXT    NOT NULL UNIQUE,
    specialty_id       INTEGER NOT NULL REFERENCES specialties(specialty_id),
    department_id      INTEGER NOT NULL REFERENCES departments(department_id),
    supervisor_id      INTEGER REFERENCES providers(provider_id),
    hire_date          DATE    NOT NULL,
    email              TEXT,
    employment_status  TEXT    NOT NULL
);
CREATE TABLE patients (
    patient_id             INTEGER PRIMARY KEY,
    medical_record_number  TEXT    NOT NULL UNIQUE,
    first_name             TEXT    NOT NULL,
    last_name              TEXT    NOT NULL,
    date_of_birth          DATE    NOT NULL,
    sex                    TEXT    NOT NULL,
    phone_number           TEXT,
    email                  TEXT,
    street_address         TEXT,
    city                   TEXT    NOT NULL,
    state                  TEXT    NOT NULL,
    postal_code            TEXT    NOT NULL,
    registered_on          DATE    NOT NULL,
    preferred_language     TEXT    NOT NULL
);
CREATE TABLE insurers (
    payer_code    TEXT    PRIMARY KEY,
    insurer_name  TEXT    NOT NULL,
    payer_type    TEXT    NOT NULL,
    phone         TEXT
);
CREATE TABLE insurance_plans (
    plan_id          INTEGER PRIMARY KEY,
    payer_code       TEXT    NOT NULL REFERENCES insurers(payer_code),
    plan_name        TEXT    NOT NULL,
    plan_tier        TEXT    NOT NULL,
    monthly_premium  NUMERIC NOT NULL
);
CREATE TABLE patient_coverage (
    coverage_id       INTEGER PRIMARY KEY,
    patient_id        INTEGER NOT NULL REFERENCES patients(patient_id),
    plan_id           INTEGER NOT NULL REFERENCES insurance_plans(plan_id),
    member_number     TEXT    NOT NULL,
    effective_date    DATE    NOT NULL,
    termination_date  DATE,
    is_primary        INTEGER NOT NULL
);
CREATE TABLE encounters (
    encounter_id     INTEGER PRIMARY KEY,
    patient_id       INTEGER NOT NULL REFERENCES patients(patient_id),
    provider_id      INTEGER NOT NULL REFERENCES providers(provider_id),
    department_id    INTEGER NOT NULL REFERENCES departments(department_id),
    encounter_type   TEXT    NOT NULL,
    admitted_at      TIMESTAMP NOT NULL,
    discharged_at    TIMESTAMP,
    status           TEXT    NOT NULL,
    disposition      TEXT,
    chief_complaint  TEXT
);
CREATE TABLE diagnosis_codes (
    icd10_code        TEXT    PRIMARY KEY,
    code_description  TEXT    NOT NULL,
    code_category     TEXT    NOT NULL,
    is_chronic        INTEGER NOT NULL
);
CREATE TABLE encounter_diagnoses (
    encounter_diagnosis_id  INTEGER PRIMARY KEY,
    encounter_id            INTEGER NOT NULL REFERENCES encounters(encounter_id),
    icd10_code              TEXT    NOT NULL REFERENCES diagnosis_codes(icd10_code),
    diagnosis_rank          INTEGER NOT NULL,
    recorded_on             DATE    NOT NULL
);
CREATE TABLE procedures (
    procedure_id      INTEGER PRIMARY KEY,
    encounter_id      INTEGER NOT NULL REFERENCES encounters(encounter_id),
    provider_id       INTEGER NOT NULL REFERENCES providers(provider_id),
    cpt_code          TEXT    NOT NULL,
    procedure_name    TEXT    NOT NULL,
    performed_on      DATE    NOT NULL,
    duration_minutes  INTEGER NOT NULL,
    outcome           TEXT    NOT NULL
);
CREATE TABLE medications (
    medication_id      INTEGER PRIMARY KEY,
    medication_name    TEXT    NOT NULL,
    generic_name       TEXT    NOT NULL,
    route              TEXT    NOT NULL,
    therapeutic_class  TEXT    NOT NULL,
    is_controlled      INTEGER NOT NULL
);
CREATE TABLE prescriptions (
    prescription_id   INTEGER PRIMARY KEY,
    encounter_id      INTEGER NOT NULL REFERENCES encounters(encounter_id),
    patient_id        INTEGER NOT NULL REFERENCES patients(patient_id),
    medication_id     INTEGER NOT NULL REFERENCES medications(medication_id),
    provider_id       INTEGER NOT NULL REFERENCES providers(provider_id),
    dose_text         TEXT    NOT NULL,
    start_date        DATE    NOT NULL,
    days_supply       INTEGER NOT NULL,
    refills_allowed   INTEGER NOT NULL,
    status            TEXT    NOT NULL
);
CREATE TABLE lab_tests (
    lab_test_id      INTEGER PRIMARY KEY,
    test_name        TEXT    NOT NULL,
    unit             TEXT    NOT NULL,
    reference_low    NUMERIC,
    reference_high   NUMERIC,
    panel_name       TEXT    NOT NULL
);
CREATE TABLE lab_results (
    lab_result_id   INTEGER PRIMARY KEY,
    encounter_id    INTEGER NOT NULL REFERENCES encounters(encounter_id),
    lab_test_id     INTEGER NOT NULL REFERENCES lab_tests(lab_test_id),
    result_value    NUMERIC NOT NULL,
    abnormal_flag   TEXT    NOT NULL,
    collected_at    TIMESTAMP NOT NULL
);
CREATE TABLE allergies (
    allergy_id   INTEGER PRIMARY KEY,
    patient_id   INTEGER NOT NULL REFERENCES patients(patient_id),
    substance    TEXT    NOT NULL,
    reaction     TEXT    NOT NULL,
    severity     TEXT    NOT NULL,
    noted_on     DATE    NOT NULL
);
CREATE TABLE appointments (
    appointment_id  INTEGER PRIMARY KEY,
    patient_id      INTEGER NOT NULL REFERENCES patients(patient_id),
    provider_id     INTEGER NOT NULL REFERENCES providers(provider_id),
    department_id   INTEGER NOT NULL REFERENCES departments(department_id),
    scheduled_for   TIMESTAMP NOT NULL,
    status          TEXT    NOT NULL,
    visit_reason    TEXT    NOT NULL
);
CREATE TABLE claims (
    claim_id        INTEGER PRIMARY KEY,
    encounter_id    INTEGER NOT NULL REFERENCES encounters(encounter_id),
    coverage_id     INTEGER NOT NULL REFERENCES patient_coverage(coverage_id),
    billed_amount   NUMERIC NOT NULL,
    allowed_amount  NUMERIC NOT NULL,
    claim_status    TEXT    NOT NULL,
    submitted_on    DATE    NOT NULL
);
CREATE TABLE claim_payments (
    payment_id       INTEGER PRIMARY KEY,
    claim_id         INTEGER NOT NULL REFERENCES claims(claim_id),
    paid_amount      NUMERIC NOT NULL,
    payment_method   TEXT    NOT NULL,
    paid_on          DATE    NOT NULL,
    remittance_note  TEXT
);
"""

DEPARTMENTS = [
    ("Emergency", "Main", "2100", "CC-100"),
    ("Cardiology", "Heart Center", "2200", "CC-110"),
    ("Oncology", "Cancer Center", "2300", "CC-120"),
    ("Pediatrics", "North Wing", "2400", "CC-130"),
    ("Orthopedics", "South Wing", "2500", "CC-140"),
    ("Internal Medicine", "Main", "2600", "CC-150"),
    ("Radiology", "Main", "2700", "CC-160"),
    ("Obstetrics", "North Wing", "2800", "CC-170"),
    ("Neurology", "Heart Center", "2900", "CC-180"),
    ("Laboratory", "Main", "3000", "CC-190"),
]
SPECIALTIES = [
    ("Emergency Medicine", "Acute Care"), ("Cardiology", "Medicine"),
    ("Medical Oncology", "Cancer Services"), ("Pediatrics", "Medicine"),
    ("Orthopedic Surgery", "Surgery"), ("Internal Medicine", "Medicine"),
    ("Diagnostic Radiology", "Diagnostics"), ("Obstetrics and Gynecology", "Womens Health"),
    ("Neurology", "Medicine"), ("Clinical Pathology", "Diagnostics"),
    ("Anesthesiology", "Surgery"), ("Family Medicine", "Primary Care"),
]
FIRST_NAMES = ["Amara", "Benedict", "Carlos", "Dana", "Elena", "Farid", "Grace", "Hiroshi",
               "Imani", "Jonas", "Katarina", "Liam", "Marisol", "Nadia", "Omar", "Priya",
               "Quentin", "Rosa", "Samuel", "Teresa", "Ulrich", "Valentina", "Wesley",
               "Ximena", "Yusuf", "Zara"]
LAST_NAMES = ["Abara", "Bennett", "Castillo", "Dimitrov", "Eriksen", "Fontaine", "Gallagher",
              "Haddad", "Ibarra", "Jensen", "Kowalski", "Lindqvist", "Moreau", "Nakamura",
              "Okafor", "Petrov", "Quintero", "Rasmussen", "Silva", "Tanaka", "Ueda",
              "Vasquez", "Whitfield", "Xiong", "Yamamoto", "Zielinski"]
CITIES = [("Baltimore", "MD", "21201"), ("Rockville", "MD", "20850"),
          ("Arlington", "VA", "22201"), ("Bethesda", "MD", "20814"),
          ("Alexandria", "VA", "22301"), ("College Park", "MD", "20740"),
          ("Silver Spring", "MD", "20901"), ("Reston", "VA", "20190")]
STREETS = ["Maple", "Cedar", "Chestnut", "Linden", "Juniper", "Birch", "Hawthorn", "Sycamore"]
LANGUAGES = ["English", "Spanish", "Mandarin", "Amharic", "French"]
SEXES = ["F", "M", "Other"]
EMPLOYMENT = ["Active", "On Leave", "Retired"]
ENCOUNTER_TYPES = ["Inpatient", "Outpatient", "Emergency", "Telehealth", "Observation"]
ENCOUNTER_STATUS = ["Open", "Closed", "Cancelled"]
DISPOSITIONS = ["Home", "Transferred", "Skilled Nursing", "Expired"]
COMPLAINTS = ["Chest pain", "Shortness of breath", "Abdominal pain", "Fever", "Headache",
              "Back pain", "Dizziness", "Routine follow-up", "Persistent cough",
              "Elevated blood sugar"]
ICD = [
    ("E11.9", "Type 2 diabetes mellitus without complications", "Endocrine", 1),
    ("I10", "Essential hypertension", "Circulatory", 1),
    ("J45.909", "Unspecified asthma, uncomplicated", "Respiratory", 1),
    ("I25.10", "Atherosclerotic heart disease of native coronary artery", "Circulatory", 1),
    ("N18.3", "Chronic kidney disease, stage 3", "Genitourinary", 1),
    ("F41.9", "Anxiety disorder, unspecified", "Mental health", 1),
    ("M54.5", "Low back pain", "Musculoskeletal", 0),
    ("J18.9", "Pneumonia, unspecified organism", "Respiratory", 0),
    ("R07.9", "Chest pain, unspecified", "Symptoms", 0),
    ("K21.9", "Gastro-esophageal reflux disease without esophagitis", "Digestive", 1),
    ("E78.5", "Hyperlipidemia, unspecified", "Endocrine", 1),
    ("A41.9", "Sepsis, unspecified organism", "Infectious", 0),
    ("O80", "Encounter for full-term uncomplicated delivery", "Pregnancy", 0),
    ("C50.911", "Malignant neoplasm of unspecified site of right female breast", "Neoplasms", 1),
    ("S52.501", "Unspecified fracture of the lower end of right radius", "Injury", 0),
    ("Z00.00", "Encounter for general adult medical examination", "Preventive", 0),
]
MEDS = [
    ("Lisinopril", "lisinopril", "Oral", "ACE inhibitor", 0),
    ("Metformin", "metformin hydrochloride", "Oral", "Biguanide", 0),
    ("Atorvastatin", "atorvastatin calcium", "Oral", "Statin", 0),
    ("Albuterol", "albuterol sulfate", "Inhalation", "Beta agonist", 0),
    ("Amoxicillin", "amoxicillin", "Oral", "Penicillin antibiotic", 0),
    ("Oxycodone", "oxycodone hydrochloride", "Oral", "Opioid analgesic", 1),
    ("Furosemide", "furosemide", "Oral", "Loop diuretic", 0),
    ("Insulin Glargine", "insulin glargine", "Subcutaneous", "Long-acting insulin", 0),
    ("Ceftriaxone", "ceftriaxone sodium", "IV", "Cephalosporin antibiotic", 0),
    ("Sertraline", "sertraline hydrochloride", "Oral", "SSRI", 0),
    ("Warfarin", "warfarin sodium", "Oral", "Anticoagulant", 0),
    ("Prednisone", "prednisone", "Oral", "Corticosteroid", 0),
]
LAB_TESTS = [
    ("Hemoglobin A1c", "%", 4.0, 5.7, "Diabetes Panel"),
    ("Fasting Glucose", "mg/dL", 70.0, 99.0, "Diabetes Panel"),
    ("Total Cholesterol", "mg/dL", 125.0, 200.0, "Lipid Panel"),
    ("LDL Cholesterol", "mg/dL", 0.0, 100.0, "Lipid Panel"),
    ("Creatinine", "mg/dL", 0.6, 1.3, "Renal Panel"),
    ("Potassium", "mmol/L", 3.5, 5.1, "Basic Metabolic Panel"),
    ("Sodium", "mmol/L", 135.0, 145.0, "Basic Metabolic Panel"),
    ("White Blood Cell Count", "10^9/L", 4.0, 11.0, "Complete Blood Count"),
    ("Hemoglobin", "g/dL", 12.0, 17.5, "Complete Blood Count"),
    ("Platelet Count", "10^9/L", 150.0, 400.0, "Complete Blood Count"),
    ("Troponin I", "ng/mL", 0.0, 0.04, "Cardiac Panel"),
    ("C-Reactive Protein", "mg/L", 0.0, 3.0, "Inflammation Panel"),
]
ABNORMAL = ["Normal", "High", "Low", "Critical"]
PROCEDURES = [
    ("99285", "Emergency department visit, high severity"),
    ("93000", "Electrocardiogram, routine with interpretation"),
    ("71046", "Chest radiograph, two views"),
    ("45378", "Diagnostic colonoscopy"),
    ("27447", "Total knee arthroplasty"),
    ("36415", "Collection of venous blood by venipuncture"),
    ("70450", "Computed tomography of head without contrast"),
    ("59400", "Routine obstetric care including vaginal delivery"),
    ("31500", "Endotracheal intubation, emergency"),
    ("20610", "Arthrocentesis of a major joint"),
]
OUTCOMES = ["Completed", "Completed with complication", "Aborted"]
SUBSTANCES = ["Penicillin", "Peanuts", "Latex", "Shellfish", "Sulfa drugs", "Iodine contrast",
              "Bee venom", "Ibuprofen"]
REACTIONS = ["Hives", "Anaphylaxis", "Swelling", "Rash", "Nausea", "Difficulty breathing"]
SEVERITY = ["Mild", "Moderate", "Severe"]
APPT_STATUS = ["Scheduled", "Completed", "No-Show", "Cancelled", "Rescheduled"]
VISIT_REASONS = ["Annual physical", "Medication review", "Post-operative check",
                 "New patient consult", "Imaging review", "Lab follow-up",
                 "Chronic disease management", "Vaccination"]
INSURERS = [
    ("AET", "Aetna Health", "Commercial", "+1-800-555-0101"),
    ("BCBS", "Blue Cross Blue Shield", "Commercial", "+1-800-555-0102"),
    ("CIG", "Cigna Healthcare", "Commercial", "+1-800-555-0103"),
    ("MCR", "Medicare Part B", "Medicare", "+1-800-555-0104"),
    ("MCD", "State Medicaid", "Medicaid", "+1-800-555-0105"),
    ("UHC", "United Healthcare", "Commercial", "+1-800-555-0106"),
    ("SELF", "Self Pay", "Self-Pay", None),
]
PLAN_TIERS = ["Bronze", "Silver", "Gold", "Platinum"]
CLAIM_STATUS = ["Submitted", "Approved", "Denied", "Partially Paid"]
PAYMENT_METHODS = ["EFT", "Check", "Virtual Card"]
RX_STATUS = ["Active", "Completed", "Discontinued"]


def _day(rng: random.Random) -> date:
    return START + timedelta(days=rng.randint(0, SPAN))


def _stamp(day: date, rng: random.Random) -> str:
    return datetime(day.year, day.month, day.day, rng.randint(6, 21),
                    rng.choice((0, 15, 30, 45))).isoformat(sep=" ")


def build(path: str) -> None:
    rng = random.Random(SEED)
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    conn.executescript(DDL)

    def insert(table: str, rows: list[tuple]) -> None:
        if not rows:
            return
        marks = ",".join("?" * len(rows[0]))
        conn.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)

    insert("departments", [(i, *d) for i, d in enumerate(DEPARTMENTS, start=1)])
    insert("specialties", [(i, *s) for i, s in enumerate(SPECIALTIES, start=1)])

    # providers: the first 8 are supervisors, everyone else reports to one of them
    providers = []
    for pid in range(1, 61):
        first = FIRST_NAMES[(pid * 7) % len(FIRST_NAMES)]
        last = LAST_NAMES[(pid * 11) % len(LAST_NAMES)]
        supervisor = None if pid <= 8 else 1 + (pid % 8)
        providers.append((
            pid, first, last, f"1{600000000 + pid * 1237:09d}",
            1 + (pid % len(SPECIALTIES)), 1 + (pid % len(DEPARTMENTS)), supervisor,
            (date(2012, 1, 1) + timedelta(days=rng.randint(0, 4800))).isoformat(),
            f"{first.lower()}.{last.lower()}@stmartin-health.example.org",
            EMPLOYMENT[0] if pid % 11 else EMPLOYMENT[1 + pid % 2],
        ))
    insert("providers", providers)

    patients = []
    for pid in range(1, 401):
        first = FIRST_NAMES[(pid * 5) % len(FIRST_NAMES)]
        last = LAST_NAMES[(pid * 3) % len(LAST_NAMES)]
        city, state, postal = CITIES[pid % len(CITIES)]
        born = date(1935, 1, 1) + timedelta(days=rng.randint(0, 31000))
        patients.append((
            pid, f"MRN{400000 + pid * 17}", first, last, born.isoformat(),
            SEXES[pid % 3] if pid % 17 else SEXES[2],
            f"+1-301-555-{1000 + pid:04d}",
            f"{first.lower()}.{last.lower()}{pid}@example.com",
            f"{100 + pid * 3} {STREETS[pid % len(STREETS)]} Street",
            city, state, postal,
            (START - timedelta(days=rng.randint(0, 2200))).isoformat(),
            LANGUAGES[0] if pid % 6 else LANGUAGES[1 + pid % 4],
        ))
    insert("patients", patients)

    insert("insurers", list(INSURERS))
    plans = []
    for plan_id in range(1, 25):
        payer = INSURERS[plan_id % len(INSURERS)][0]
        tier = PLAN_TIERS[plan_id % len(PLAN_TIERS)]
        plans.append((plan_id, payer, f"{payer} {tier} {2024 + plan_id % 3}", tier,
                      round(120 + 37.5 * (plan_id % 9), 2)))
    insert("insurance_plans", plans)

    coverage = []
    for cid in range(1, 481):
        patient = 1 + (cid - 1) % 400
        plan = 1 + (cid * 7) % 24
        effective = date(2023, 1, 1) + timedelta(days=rng.randint(0, 900))
        terminated = None if cid % 6 else (effective + timedelta(days=730)).isoformat()
        coverage.append((cid, patient, plan, f"MBR{90000 + cid * 13}", effective.isoformat(),
                         terminated, 1 if cid <= 400 else 0))
    insert("patient_coverage", coverage)

    encounters = []
    for eid in range(1, 1601):
        day = _day(rng)
        kind = ENCOUNTER_TYPES[eid % len(ENCOUNTER_TYPES)]
        status = ENCOUNTER_STATUS[0] if eid % 9 == 0 else (
            ENCOUNTER_STATUS[2] if eid % 37 == 0 else ENCOUNTER_STATUS[1])
        if status == "Cancelled":
            discharged, disposition = None, None
        elif status == "Open":
            discharged, disposition = None, None
        else:
            stay = rng.randint(1, 9) if kind == "Inpatient" else 0
            discharged = _stamp(day + timedelta(days=stay), rng)
            disposition = DISPOSITIONS[0] if eid % 13 else DISPOSITIONS[1 + eid % 3]
        provider = rng.randint(1, 60)
        # the encounter normally happens in the provider's own department
        department = (providers[provider - 1][5] if eid % 7
                      else 1 + (eid % len(DEPARTMENTS)))
        encounters.append((eid, rng.randint(1, 400), provider, department, kind,
                           _stamp(day, rng), discharged, status, disposition,
                           COMPLAINTS[eid % len(COMPLAINTS)]))
    insert("encounters", encounters)

    insert("diagnosis_codes", list(ICD))
    diagnoses = []
    did = 0
    for eid in range(1, 1601):
        for rank in range(1, 1 + (1 if eid % 3 else 2)):
            did += 1
            code = ICD[(eid * rank * 5) % len(ICD)][0]
            recorded = encounters[eid - 1][5][:10]
            diagnoses.append((did, eid, code, rank, recorded))
    insert("encounter_diagnoses", diagnoses)

    procedures = []
    pid = 0
    for eid in range(1, 1601):
        if eid % 2:
            continue
        pid += 1
        cpt, label = PROCEDURES[(eid * 3) % len(PROCEDURES)]
        procedures.append((pid, eid, 1 + (eid * 5) % 60, cpt, label,
                           encounters[eid - 1][5][:10], 15 * (1 + pid % 12),
                           OUTCOMES[0] if pid % 17 else OUTCOMES[1 + pid % 2]))
    insert("procedures", procedures)

    insert("medications", [(i, *m) for i, m in enumerate(MEDS, start=1)])
    prescriptions = []
    rx = 0
    for eid in range(1, 1601):
        for _ in range(1 if eid % 4 else 2):
            rx += 1
            encounter = encounters[eid - 1]
            prescriptions.append((rx, eid, encounter[1], 1 + (rx * 5) % len(MEDS),
                                  encounter[2], f"{rng.choice((5, 10, 20, 40))} mg daily",
                                  encounter[5][:10], rng.choice((7, 14, 30, 90)), rx % 4,
                                  RX_STATUS[rx % 3]))
    insert("prescriptions", prescriptions)

    insert("lab_tests", [(i, *t) for i, t in enumerate(LAB_TESTS, start=1)])
    # encounters carrying a diabetes code always get a Hemoglobin A1c result (test 1)
    diabetic = {row[1] for row in diagnoses if row[2] == "E11.9"}
    results = []
    lab = 0
    for eid in range(1, 1601):
        slots = max(1, eid % 3) if eid in diabetic else eid % 3
        for slot in range(slots):
            lab += 1
            test = 1 if (slot == 0 and eid in diabetic) else 1 + (lab * 7) % len(LAB_TESTS)
            low, high = LAB_TESTS[test - 1][2], LAB_TESTS[test - 1][3]
            low = 0.0 if low is None else low
            high = low + 1 if high is None else high
            value = round(low + (high - low) * rng.uniform(-0.2, 1.4), 2)
            if value < low:
                flag = ABNORMAL[2]
            elif value > high * 1.3:
                flag = ABNORMAL[3]
            elif value > high:
                flag = ABNORMAL[1]
            else:
                flag = ABNORMAL[0]
            results.append((lab, eid, test, value, flag,
                            _stamp(date.fromisoformat(encounters[eid - 1][5][:10]), rng)))
    insert("lab_results", results)

    allergies = []
    for aid in range(1, 321):
        noted = date(2019, 1, 1) + timedelta(days=rng.randint(0, 2500))
        allergies.append((aid, 1 + (aid * 11) % 400, SUBSTANCES[aid % len(SUBSTANCES)],
                          REACTIONS[aid % len(REACTIONS)], SEVERITY[aid % 3],
                          noted.isoformat()))
    insert("allergies", allergies)

    appointments = []
    for aid in range(1, 1401):
        day = _day(rng)
        provider = rng.randint(1, 60)
        appointments.append((aid, rng.randint(1, 400), provider,
                             providers[provider - 1][5], _stamp(day, rng),
                             APPT_STATUS[1] if aid % 3 else APPT_STATUS[(aid // 3) % 5],
                             VISIT_REASONS[aid % len(VISIT_REASONS)]))
    insert("appointments", appointments)

    claims = []
    claim = 0
    for eid in range(1, 1601):
        if eid % 4 == 0:
            continue                        # not every encounter is billed
        claim += 1
        billed = round(180 + 73.5 * (claim % 40) + 12.25 * (claim % 7), 2)
        status = CLAIM_STATUS[0] if claim % 11 == 0 else CLAIM_STATUS[1 + claim % 3]
        allowed = 0.0 if status == "Denied" else round(billed * rng.uniform(0.45, 0.92), 2)
        submitted = date.fromisoformat(encounters[eid - 1][5][:10]) + timedelta(
            days=rng.randint(1, 20))
        claims.append((claim, eid, 1 + (claim * 3) % 480, billed, allowed, status,
                       submitted.isoformat()))
    insert("claims", claims)

    payments = []
    pay = 0
    for row in claims:
        claim_id, _eid, _cov, _billed, allowed, status, submitted = row
        if status not in ("Approved", "Partially Paid"):
            continue
        pay += 1
        share = 1.0 if status == "Approved" else 0.6
        payments.append((pay, claim_id, round(allowed * share, 2),
                         PAYMENT_METHODS[pay % len(PAYMENT_METHODS)],
                         (date.fromisoformat(submitted) + timedelta(
                             days=rng.randint(5, 45))).isoformat(),
                         None if pay % 3 else f"Remit batch {2000 + pay // 25}"))
    insert("claim_payments", payments)

    conn.commit()
    conn.execute("PRAGMA page_size=4096")
    conn.isolation_level = None
    conn.execute("VACUUM")
    conn.close()


def sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def main(argv=None) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=os.path.join(root, "data", "healthcare.db"))
    parser.add_argument("--check", action="store_true",
                        help="build into a temporary file and print its hash")
    args = parser.parse_args(argv)
    if args.check:
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "healthcare.db")
            build(target)
            print(sha256(target), os.path.getsize(target))
        return 0
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    build(args.out)
    print(f"{args.out} {sha256(args.out)} {os.path.getsize(args.out)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
