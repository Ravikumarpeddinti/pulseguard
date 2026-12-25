"""Safe Medicare & Health Guidance Assistant with local knowledge base and optional LLM hook.

Educational guidance and triage only — never diagnoses conditions or prescribes medications.
Conversations are stateless and never stored in PulseGuard's SQLite database.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.models import (
    MedicareChatIn,
    MedicareChatOut,
    PatientContext,
    TriageLevel,
)

MEDICAL_DISCLAIMER = (
    "Educational guidance only — this assistant is not a doctor and cannot diagnose medical "
    "conditions or prescribe medications/dosages. Always consult a licensed clinician or "
    "pharmacist before starting, stopping, or changing any treatment. For emergencies, call "
    "your local emergency number (e.g., 911 in the US, 112 in the EU/India) immediately."
)

SYSTEM_PROMPT = (
    "You are a careful, empathetic Medicare & Health Guidance Assistant. "
    "STRICT SAFETY RULES:\n"
    "1. Provide educational health information, symptom triage level, general care/OTC "
    "considerations, Medicare coverage guidance, and questions the patient can ask a doctor.\n"
    "2. NEVER provide a definitive medical diagnosis.\n"
    "3. NEVER prescribe medications or exact personalized doses.\n"
    "4. Always flag potential medication interactions, allergies, pregnancy, or chronic-condition "
    "precautions when relevant.\n"
    "5. Recommend emergency services immediately for red-flag symptoms.\n"
    "6. Keep answers clear, structured, concise, and easy for a patient to understand."
)

QUICK_TOPICS: List[Dict[str, str]] = [
    {
        "title": "Medicare Parts A–D",
        "prompt": "Can you explain Medicare Part A, Part B, Part C, and Part D simply?",
    },
    {
        "title": "Enrollment Windows",
        "prompt": "When can I enroll in or change my Medicare plan?",
    },
    {
        "title": "Fever & Body Aches",
        "prompt": "I have a mild fever and body aches since yesterday. What should I monitor and ask my doctor?",
    },
    {
        "title": "Cough & Cold Care",
        "prompt": "I have a cough, sore throat, and congestion. What safe general care options help?",
    },
    {
        "title": "Headache Guidance",
        "prompt": "I have a recurring headache after work. What possible factors and OTC precautions apply?",
    },
    {
        "title": "Medication Safety",
        "prompt": "How do I safely check OTC pain relievers and avoid drug interactions?",
    },
]

_RED_FLAG_PATTERNS: List[Tuple[str, str]] = [
    (
        r"\b(chest pain|chest pressure|chest tightness|heart attack|pain radiating to (my )?(left )?arm|crushing chest)\b",
        "Possible cardiac emergency (chest pain/pressure).",
    ),
    (
        r"\b(can'?t breathe|cannot breathe|trouble breathing|difficulty breathing|shortness of breath|gasping|choking|blue lips)\b",
        "Severe breathing difficulty or airway concern.",
    ),
    (
        r"\b(stroke|face droop|facial droop|slurred speech|sudden numbness|sudden weakness|one side of (my )?body|sudden confusion|sudden vision loss)\b",
        "Possible stroke warning signs (FAST: Face, Arms, Speech, Time).",
    ),
    (
        r"\b(severe bleeding|won'?t stop bleeding|coughing up blood|vomiting blood|black tarry stool)\b",
        "Severe or internal bleeding warning sign.",
    ),
    (
        r"\b(throat swelling|tongue swelling|swollen lips|anaphylaxis|severe allergic reaction|hives.*breath)\b",
        "Possible severe allergic reaction (anaphylaxis).",
    ),
    (
        r"\b(passed out|fainted|unconscious|unresponsive|seizure|convulsion)\b",
        "Loss of consciousness or seizure.",
    ),
    (
        r"\b(overdose|poisoning|swallowed.*poison|too many pills|took too much medicine)\b",
        "Possible medication overdose or poisoning.",
    ),
    (
        r"\b(suicid(e|al)|want to die|kill myself|self[- ]?harm|end my life|hurt myself)\b",
        "Immediate mental health crisis — you are not alone; help is available right now.",
    ),
    (
        r"\b(stiff neck.*fever|fever.*stiff neck|worst headache of my life|thunderclap headache)\b",
        "High-risk neurological/infection warning sign (e.g., possible meningitis or brain bleed).",
    ),
]


@dataclass(frozen=True)
class KnowledgeEntry:
    category: str
    triage: TriageLevel
    keywords: Tuple[str, ...]
    title: str
    reply: str
    otc_and_care: Tuple[str, ...] = field(default_factory=tuple)
    questions: Tuple[str, ...] = field(default_factory=tuple)
    safety: Tuple[str, ...] = field(default_factory=tuple)


KNOWLEDGE_BASE: List[KnowledgeEntry] = [
    KnowledgeEntry(
        category="medicare_coverage",
        triage=TriageLevel.INFO,
        keywords=("part a", "part b", "part c", "part d", "medicare parts", "advantage", "medigap", "supplement"),
        title="Overview of Medicare Parts A, B, C, D & Medigap",
        reply=(
            "Original Medicare and supplemental options break down into four main parts:\n"
            "• **Part A (Hospital Insurance):** Helps cover inpatient hospital stays, skilled nursing "
            "facility care (short-term), hospice, and some home health care.\n"
            "• **Part B (Medical Insurance):** Helps cover doctor visits, outpatient care, preventive "
            "services (like Annual Wellness Visits & screenings), lab tests, and durable medical equipment.\n"
            "• **Part C (Medicare Advantage):** All-in-one plans offered by Medicare-approved private insurers "
            "that bundle Part A & Part B (and usually Part D), often with extra benefits like dental/vision "
            "and provider networks (HMO/PPO).\n"
            "• **Part D (Prescription Drug Coverage):** Helps cover the cost of outpatient prescription drugs "
            "via standalone plans (with Original Medicare) or bundled inside Part C.\n"
            "• **Medigap (Medicare Supplement):** Optional private policies paired with Original Medicare "
            "to help pay out-of-pocket costs like deductibles, copays, and coinsurance."
        ),
        otc_and_care=(
            "Compare your current doctors and regular prescriptions against each plan's formulary and network.",
            "Check official current-year premiums and deductibles on medicare.gov before enrolling.",
        ),
        questions=(
            "Are my primary care doctor and specialists in-network for this Medicare Advantage plan?",
            "Are all my current prescriptions on the plan's Part D formulary, and what tier are they?",
            "What is the annual out-of-pocket maximum compared to Original Medicare + Medigap?",
        ),
        safety=(
            "You cannot hold both a Medicare Advantage (Part C) plan and a Medigap policy at the same time.",
        ),
    ),
    KnowledgeEntry(
        category="medicare_coverage",
        triage=TriageLevel.INFO,
        keywords=("enroll", "enrollment", "sign up", "open enrollment", "aep", "iep", "gep", "sep", "deadline", "when can i"),
        title="Medicare Enrollment Periods",
        reply=(
            "Medicare has specific enrollment windows so you can avoid late-enrollment penalties:\n"
            "• **Initial Enrollment Period (IEP):** 7-month window starting 3 months before the month you "
            "turn 65, your birthday month, and 3 months after.\n"
            "• **Annual Open Enrollment (AEP):** October 15 – December 7 each year to switch Medicare Advantage "
            "or Part D plans (coverage starts January 1).\n"
            "• **Medicare Advantage Open Enrollment:** January 1 – March 31 (only if already in Part C) to "
            "switch Advantage plans or return to Original Medicare.\n"
            "• **General Enrollment Period (GEP):** January 1 – March 31 if you missed your IEP.\n"
            "• **Special Enrollment Period (SEP):** Triggered by qualifying life events (losing employer coverage, "
            "moving out of a plan's service area, or qualifying for Extra Help/Medicaid)."
        ),
        otc_and_care=(
            "Verify exact rules and dates for your state at medicare.gov or call 1-800-MEDICARE (1-800-633-4227).",
            "Free unbiased help is available through your state's SHIP (State Health Insurance Assistance Program).",
        ),
        questions=(
            "Does my current employer coverage count as 'creditable coverage' for delaying Part B or Part D?",
            "Do I qualify for a Special Enrollment Period or Extra Help / Medicare Savings Program?",
        ),
    ),
    KnowledgeEntry(
        category="medicare_coverage",
        triage=TriageLevel.INFO,
        keywords=("preventive", "wellness visit", "screening", "vaccine", "flu shot", "extra help", "cost", "deductible", "copay", "coverage", "cover", "medicare"),
        title="Medicare Preventive Care, Costs & Assistance",
        reply=(
            "Medicare covers many **preventive services** under Part B—including the **Annual Wellness Visit**, "
            "flu/pneumococcal/COVID-19 vaccines, and recommended cancer or diabetes screenings—often with no "
            "out-of-pocket cost when performed by a participating provider.\n"
            "If drug or premium costs are a barrier, ask about **Extra Help** (Low-Income Subsidy for Part D) "
            "and **Medicare Savings Programs** through your state Medicaid office."
        ),
        otc_and_care=(
            "Bring a complete list of prescriptions, OTC supplements, and allergies to your Annual Wellness Visit.",
            "Confirm current-year Part A/B deductibles and Part D caps directly on medicare.gov.",
        ),
        questions=(
            "Is this screening or wellness visit fully covered under Medicare Part B with no coinsurance?",
            "Do I qualify for Extra Help or a Medicare Savings Program to lower monthly premiums?",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.HOME_CARE,
        keywords=("fever", "temperature", "chills", "body ache", "body aches", "flu"),
        title="Fever & Body Aches — Educational Guidance",
        reply=(
            "A mild fever is often the body's response to a common viral infection (like a cold or flu) "
            "or occasionally a bacterial infection. Focus on rest, steady hydration, and monitoring how the "
            "temperature and symptoms evolve over the next 24–48 hours.\n"
            "Seek prompt medical evaluation if the fever is very high (e.g., ≥ 103°F / 39.4°C in adults), "
            "lasts more than 3 days, keeps returning, or comes with severe pain, rash, or confusion."
        ),
        otc_and_care=(
            "Rest in a comfortable room, drink water/broth/electrolyte fluids frequently, and wear light clothing.",
            "Common OTC options for fever/aches include **acetaminophen (paracetamol)** or **NSAIDs (ibuprofen/naproxen)** — always follow the package label and check with a pharmacist for your conditions.",
            "Track your temperature, onset time, and other symptoms to share with your clinician.",
        ),
        questions=(
            "Could my fever be viral, bacterial, or related to a recent medication or vaccine?",
            "At what temperature or duration should I come in for a test or urgent evaluation?",
            "Which fever reducer is safest given my current medications and medical history?",
        ),
        safety=(
            "Never double-dose OTC medicines — many multi-symptom cold/flu products already contain acetaminophen.",
            "For infants under 3 months with any fever (≥ 100.4°F / 38°C), seek immediate medical care.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.HOME_CARE,
        keywords=("cough", "cold", "sore throat", "congestion", "runny nose", "sinus", "phlegm", "mucus"),
        title="Cough, Cold & Sore Throat — Educational Guidance",
        reply=(
            "Most mild upper-respiratory symptoms (cough, sore throat, congestion) are caused by viral "
            "infections, allergies, or dry air and typically improve within 7–10 days. Antibiotics do **not** "
            "treat viruses.\n"
            "Check in with a healthcare provider if symptoms worsen after 7–10 days, you develop high fever, "
            "severe throat pain/trouble swallowing, wheezing, or ear/sinus pain."
        ),
        otc_and_care=(
            "Warm salt-water gargles, honey in warm tea (adults and children over 1 year old only), steam/cool-mist humidifier, and saline nasal spray.",
            "Hydrate well and avoid smoke/irritants.",
            "OTC options pharmacists often discuss: throat lozenges, saline spray, antihistamines, or decongestants — choose single-ingredient products when possible.",
        ),
        questions=(
            "Should I test for COVID-19, flu, or strep throat based on my symptoms?",
            "Are oral decongestants safe with my blood pressure or heart history?",
            "When would a persistent cough warrant a chest exam or prescription?",
        ),
        safety=(
            "Do not give honey to babies under 1 year old.",
            "Oral decongestants (like pseudoephedrine/phenylephrine) can raise blood pressure and heart rate.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.PRIMARY_CARE,
        keywords=("headache", "migraine", "head pain", "head hurts", "tension headache"),
        title="Headache & Migraine — Educational Guidance",
        reply=(
            "Headaches are commonly linked to tension/posture, eye strain, dehydration, skipped meals, "
            "poor sleep, caffeine changes, sinus pressure, or migraines. Keeping a brief headache diary "
            "(time, triggers, duration, severity) helps a doctor pinpoint the cause.\n"
            "See a clinician promptly for frequent/new headaches, headaches after a head injury, or "
            "headaches accompanied by vision changes, fever, or vomiting."
        ),
        otc_and_care=(
            "Rest in a quiet, dimly lit room, drink a glass of water, and apply a cool or warm compress to your forehead or neck.",
            "Take screen breaks and check posture/lighting if headaches happen after work.",
            "For occasional mild headaches, pharmacists often discuss acetaminophen or NSAIDs (like ibuprofen) — avoid frequent daily use to prevent rebound headaches.",
        ),
        questions=(
            "Do my symptoms fit a tension headache, sinus issue, eye strain, or migraine?",
            "How many days per month of OTC pain-reliever use risks medication-overuse headaches?",
            "Are there safe preventive options or imaging needed for recurring headaches?",
        ),
        safety=(
            "A sudden 'worst headache of your life' or headache with stiff neck, weakness, or slurred speech is an emergency.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.HOME_CARE,
        keywords=("stomach", "nausea", "vomiting", "diarrhea", "acid reflux", "heartburn", "indigestion", "gas", "bloating", "gastric"),
        title="Stomach Upset, Reflux & GI Symptoms — Educational Guidance",
        reply=(
            "Mild stomach upset, nausea, heartburn, or short-term diarrhea often stems from dietary triggers, "
            "acid reflux, stress, mild viral gastroenteritis, or food sensitivity. Dehydration is the biggest "
            "short-term risk with vomiting or diarrhea.\n"
            "Contact a doctor if symptoms last more than 48 hours, you can't keep fluids down, have severe "
            "abdominal pain (especially lower-right), high fever, or blood in vomit/stool."
        ),
        otc_and_care=(
            "Take small, frequent sips of water or oral rehydration solution (ORS) and stick to bland foods (toast, rice, bananas, applesauce) as tolerated.",
            "For heartburn/reflux: avoid lying flat right after eating, elevate your head when sleeping, and limit spicy, fatty, or late-night meals.",
            "Pharmacists can discuss single-ingredient options such as antacids/alginate for occasional heartburn or bismuth/loperamide for mild non-bloody diarrhea (not suitable if you have a fever or bloody stool).",
        ),
        questions=(
            "Could any of my current medications (like NSAIDs or antibiotics) be irritating my stomach?",
            "Do my symptoms warrant testing for infection, H. pylori, or acid-reflux evaluation?",
        ),
        safety=(
            "Avoid NSAIDs (ibuprofen, naproxen, aspirin) when experiencing stomach pain, ulcers, or bleeding risk.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.HOME_CARE,
        keywords=("allergy", "allergies", "sneezing", "itchy eyes", "hay fever", "rash", "hives", "itching", "skin"),
        title="Allergies & Mild Skin Rash — Educational Guidance",
        reply=(
            "Seasonal/indoor allergies commonly cause sneezing, itchy eyes, or runny nose, while mild "
            "skin rashes can come from contact irritation (soaps, detergents, plants), eczema, or allergic "
            "reactions. Note any new foods, medicines, skincare products, or outdoor exposures.\n"
            "Seek urgent care for rapidly spreading rashes, painful blistering, fever with rash, or signs "
            "of skin infection (warmth, pus, worsening redness)."
        ),
        otc_and_care=(
            "Cool compresses, gentle fragrance-free moisturizer, and lukewarm showers help soothe mild itching.",
            "For respiratory allergies, saline nasal rinse and keeping windows closed on high-pollen days help reduce exposure.",
            "Pharmacists commonly review non-drowsy second-generation antihistamines (e.g., cetirizine, loratadine, fexofenadine) or mild hydrocortisone cream for small, non-infected itchy patches.",
        ),
        questions=(
            "Could this rash or allergy symptom be a side effect of a recent medication or new product?",
            "Is a steroid nasal spray or allergy testing appropriate for my ongoing symptoms?",
        ),
        safety=(
            "If itching/hives ever comes with lip/tongue/throat swelling or trouble breathing, treat it as an emergency immediately.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.PRIMARY_CARE,
        keywords=("back pain", "muscle pain", "joint pain", "knee pain", "sprain", "neck pain", "arthritis", "pain"),
        title="Muscle, Back & Joint Pain — Educational Guidance",
        reply=(
            "Mild muscle strains, back stiffness, or joint aches often improve with gentle movement, "
            "ergonomic adjustments, and short-term comfort care. Complete bed rest for back pain is usually "
            "discouraged beyond a day or two.\n"
            "Seek prompt evaluation after significant trauma/falls, or if you notice numbness/tingling down "
            "a leg, weakness, fever, or changes in bladder/bowel control."
        ),
        otc_and_care=(
            "Alternate gentle ice (first 24–48 hrs for acute swelling) or warm packs (for stiffness/tension) for 15–20 minutes at a time.",
            "Gentle stretching, short walks, and supportive posture.",
            "Topical analgesics (e.g., diclofenac gel or lidocaine/menthol patches) often have fewer whole-body side effects than oral pain pills — ask a pharmacist if they fit your history.",
        ),
        questions=(
            "Would physical therapy, targeted stretching, or imaging help evaluate this pain?",
            "Is a topical or oral pain reliever safer given my stomach, kidney, and heart history?",
        ),
        safety=(
            "Seek emergency care for sudden back pain with leg weakness or loss of bowel/bladder control.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.PRIMARY_CARE,
        keywords=("diabetes", "blood sugar", "glucose", "insulin", "blood pressure", "hypertension", "bp", "cholesterol"),
        title="Chronic Condition Monitoring (Blood Pressure & Blood Sugar)",
        reply=(
            "Ongoing conditions like **high blood pressure (hypertension)** and **diabetes** are managed "
            "best with consistent home tracking, prescribed medications, nutrition/activity habits, and "
            "regular lab checks (like A1C, kidney function, and lipids).\n"
            "Never stop or change prescribed blood pressure or diabetes medications on your own—always "
            "coordinate adjustments with your prescribing clinician."
        ),
        otc_and_care=(
            "Keep a dated log of home blood pressure or glucose readings (morning/evening) to share at visits.",
            "For blood pressure readings ≥ 180/120 with symptoms (chest pain, shortness of breath, vision changes, headache), seek emergency care.",
            "Check with a pharmacist before buying OTC cold meds or herbal supplements, as many can raise blood pressure or blood sugar.",
        ),
        questions=(
            "What are my personal target ranges for home blood pressure and blood sugar?",
            "When should I call the clinic for a high or low reading?",
            "Are there any Medicare-covered nutrition, diabetes self-management, or preventive programs I can join?",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.PRIMARY_CARE,
        keywords=("sleep", "insomnia", "tired", "fatigue", "stress", "anxiety", "dizzy", "dizziness", "vertigo"),
        title="Sleep, Fatigue, Stress & Mild Dizziness — Educational Guidance",
        reply=(
            "Persistent fatigue, poor sleep, stress, or mild dizziness can have many overlapping causes: "
            "dehydration, low iron/vitamin B12, thyroid changes, medication side effects, sleep apnea, "
            "inner-ear issues, or anxiety. Because these symptoms are broad, a routine checkup and basic "
            "labs often give the clearest answers."
        ),
        otc_and_care=(
            "Keep a regular sleep schedule, dim screens 1 hour before bed, hydrate steadily, and limit afternoon caffeine.",
            "Stand up slowly from sitting or lying down if you feel lightheaded.",
            "Write down how long symptoms have lasted and whether any new medicines or supplements were started.",
        ),
        questions=(
            "Could basic labs (CBC, iron, thyroid, B12, glucose) help explain my fatigue or dizziness?",
            "Could any of my current prescriptions be causing drowsiness, insomnia, or lightheadedness?",
            "Would screening for sleep apnea or stress/anxiety support be helpful?",
        ),
        safety=(
            "Sudden spinning dizziness with double vision, slurred speech, weakness, or fainting requires urgent/emergency evaluation.",
        ),
    ),
    KnowledgeEntry(
        category="symptom_guidance",
        triage=TriageLevel.URGENT_CARE,
        keywords=("uti", "burning urination", "painful urination", "urine", "bladder infection"),
        title="Possible Urinary Tract Symptoms — Educational Guidance",
        reply=(
            "Burning during urination, frequent urges to urinate, or cloudy/strong-smelling urine can "
            "indicate a urinary tract infection (UTI) or another irritation. Because bacterial UTIs typically "
            "require a prescription antibiotic chosen after evaluation, prompt clinic or urgent-care testing "
            "is recommended rather than relying on home remedies alone."
        ),
        otc_and_care=(
            "Drink plenty of water and avoid bladder irritants (caffeine, alcohol, spicy foods) until evaluated.",
            "Note any fever, chills, flank/lower-back pain, or blood in the urine — these require faster medical attention.",
            "Ask a clinician/pharmacist before taking OTC urinary pain relievers, which mask symptoms without curing an infection and can affect certain lab dipsticks.",
        ),
        questions=(
            "Do I need a urine test or culture to confirm the cause and select the right antibiotic?",
            "How quickly should symptoms improve once prescribed treatment begins?",
        ),
        safety=(
            "Fever, chills, nausea, or back/side pain with urinary symptoms may indicate a kidney infection — seek prompt medical care.",
        ),
    ),
    KnowledgeEntry(
        category="medication_safety",
        triage=TriageLevel.INFO,
        keywords=("medicine", "medication", "medicina", "tablet", "pill", "drug", "interaction", "otc", "ibuprofen", "acetaminophen", "paracetamol", "aspirin", "dosage", "dose"),
        title="Medication & OTC Safety Guidance",
        reply=(
            "I can't prescribe medicines or give personalized dosages, but here is how to evaluate "
            "over-the-counter (OTC) and prescription safety:\n"
            "• **Read the active ingredient:** Multi-symptom cold/flu/pain combos often share the same "
            "active ingredient (like acetaminophen), making accidental double-dosing easy.\n"
            "• **Compare drug classes carefully:** Acetaminophen (paracetamol) targets pain/fever without "
            "reducing inflammation; NSAIDs (ibuprofen, naproxen, aspirin) also reduce inflammation but can "
            "irritate the stomach or affect kidneys, blood pressure, and blood clotting.\n"
            "• **Bring your full list to a pharmacist:** Include prescriptions, OTCs, vitamins, and herbal "
            "supplements — pharmacists check for interactions quickly and usually for free."
        ),
        otc_and_care=(
            "Use the dosing cup/syringe provided for liquids rather than kitchen spoons.",
            "Ask about Medicare Part D MTM (Medication Therapy Management) if you take multiple chronic prescriptions.",
            "Never split extended-release pills or abruptly stop prescription meds without clinician guidance.",
        ),
        questions=(
            "Does this OTC product interact with my prescriptions, supplements, or health conditions?",
            "What warning signs or side effects mean I should stop taking it and call my doctor?",
            "Is there a lower-risk or generic alternative covered by my plan?",
        ),
        safety=(
            "Always follow the product label and confirm safe dosing for children, older adults, pregnancy, or liver/kidney conditions with a doctor or pharmacist.",
        ),
    ),
]


def _check_red_flags(text: str) -> Optional[str]:
    lowered = text.lower()
    for pattern, reason in _RED_FLAG_PATTERNS:
        if re.search(pattern, lowered):
            return reason
    return None


def _context_safety_notes(ctx: Optional[PatientContext]) -> List[str]:
    if not ctx:
        return []
    notes: List[str] = []
    combined_cond = (ctx.conditions or "").lower()
    combined_meds = (ctx.current_medications or "").lower()
    combined_allergy = (ctx.allergies or "").lower()

    if any(k in combined_meds for k in ("warfarin", "eliquis", "apixaban", "xarelto", "rivaroxaban", "blood thinner", "anticoagulant")):
        notes.append(
            "You noted a blood thinner/anticoagulant — avoid OTC NSAIDs (ibuprofen, naproxen, aspirin) "
            "unless your doctor specifically approves them due to bleeding risk."
        )
    if any(k in combined_cond for k in ("kidney", "renal", "ckd")):
        notes.append(
            "You noted a kidney condition — check with your doctor/pharmacist before using NSAIDs "
            "(ibuprofen, naproxen) or certain magnesium/electrolyte products."
        )
    if any(k in combined_cond for k in ("liver", "hepatic", "cirrhosis")):
        notes.append(
            "You noted a liver condition — confirm safe acetaminophen (paracetamol) limits with your clinician."
        )
    if any(k in combined_cond for k in ("high blood pressure", "hypertension", "heart")):
        notes.append(
            "You noted blood pressure/heart history — oral decongestants and frequent NSAID use can "
            "raise blood pressure; confirm safer options with a pharmacist."
        )
    if "diabet" in combined_cond:
        notes.append(
            "You noted diabetes — check labels for added sugar in syrups and verify decongestants or "
            "steroid nasal sprays with your pharmacist."
        )
    if "pregnan" in combined_cond:
        notes.append(
            "Pregnancy noted — consult your OB/GYN or midwife before taking any OTC or herbal medicine."
        )
    if "asthma" in combined_cond:
        notes.append(
            "Asthma noted — some people with asthma are sensitive to aspirin or NSAIDs; confirm with your clinician."
        )
    if ctx.allergies and ctx.allergies.strip():
        notes.append(
            f"Allergies recorded ({ctx.allergies.strip()}) — verify every active and inactive ingredient "
            "with your pharmacist before taking a new medicine."
        )
    if "penicillin" in combined_allergy:
        notes.append("Make sure your care team has your penicillin allergy flagged before any antibiotic is prescribed.")
    if ctx.age_range in ("65+", "75+", "Senior (65+)"):
        notes.append(
            "For adults 65+, older bodies clear medications more slowly — confirm senior-safe dosing and "
            "check whether the Annual Wellness Visit or Part D Medication Review applies."
        )
    return notes


def _match_knowledge(text: str) -> Optional[KnowledgeEntry]:
    lowered = text.lower()
    best_entry: Optional[KnowledgeEntry] = None
    best_score = 0
    for entry in KNOWLEDGE_BASE:
        score = 0
        for kw in entry.keywords:
            if " " in kw:
                if kw in lowered:
                    score += 3
            elif re.search(rf"\b{re.escape(kw)}\b", lowered):
                score += 2
        if score > best_score:
            best_score = score
            best_entry = entry
    return best_entry if best_score > 0 else None


def _build_local_response(payload: MedicareChatIn) -> MedicareChatOut:
    msg = payload.message.strip()
    ctx = payload.patient_context
    ctx_notes = _context_safety_notes(ctx)

    # 1. Always check emergency red flags first
    red_flag = _check_red_flags(msg)
    if red_flag:
        is_crisis = "mental health crisis" in red_flag.lower()
        care_steps = (
            [
                "Call or text **988** (Suicide & Crisis Lifeline in the US/Canada), **111** (UK), or **1800-599-0019** (Kiran Helpline, India) right now.",
                "If you are in immediate physical danger, call local emergency services (911 / 112) or go to the nearest emergency room.",
                "Stay with a trusted friend, family member, or neighbor while reaching out.",
            ]
            if is_crisis
            else [
                "Call your local emergency number immediately (**911** US/Canada, **112** EU/India, **999** UK).",
                "Do **not** drive yourself to the hospital if you are experiencing severe symptoms.",
                "Keep your list of current medications, allergies, and medical conditions ready for responders.",
            ]
        )
        return MedicareChatOut(
            reply=(
                f"**Immediate safety alert:** {red_flag}\n\n"
                "This situation needs urgent professional help right away — do not wait for an online chatbot response."
            ),
            triage_level=TriageLevel.EMERGENCY,
            category="emergency",
            provider="local-kb",
            is_emergency=True,
            otc_and_care_options=care_steps,
            questions_for_doctor=[
                "Share exact symptom onset time, current medications, and known allergies with emergency staff.",
            ],
            safety_notes=ctx_notes,
            disclaimer=MEDICAL_DISCLAIMER,
        )

    # 2. Match curated local knowledge base
    entry = _match_knowledge(msg)
    if entry:
        reply_parts = [f"**{entry.title}**\n\n{entry.reply}"]
        if ctx and (ctx.age_range or ctx.duration):
            meta = []
            if ctx.age_range:
                meta.append(f"Age: {ctx.age_range}")
            if ctx.duration:
                meta.append(f"Duration: {ctx.duration}")
            reply_parts.append(f"*Context noted — {' · '.join(meta)}.*")
        safety_all = list(entry.safety) + ctx_notes
        return MedicareChatOut(
            reply="\n\n".join(reply_parts),
            triage_level=entry.triage,
            category=entry.category,
            provider="local-kb",
            is_emergency=False,
            otc_and_care_options=list(entry.otc_and_care),
            questions_for_doctor=list(entry.questions),
            safety_notes=safety_all,
            disclaimer=MEDICAL_DISCLAIMER,
        )

    # 3. Safe general fallback when no topic matches cleanly
    return MedicareChatOut(
        reply=(
            "I can help with **general health guidance**, **symptom triage**, **medication safety checks**, "
            "and **Medicare coverage/enrollment questions** (Parts A, B, C, D, Medigap, preventive care).\n\n"
            "Try asking a specific question such as:\n"
            "• *\"What do Medicare Parts A, B, C, and D cover?\"*\n"
            "• *\"I have a mild fever and cough since yesterday — what should I monitor?\"*\n"
            "• *\"How do I avoid OTC pain reliever interactions?\"*\n\n"
            "If you add your optional age range, symptom duration, conditions, or medications in the "
            "Patient Context panel, I can also highlight tailored safety notes and questions for your doctor."
        ),
        triage_level=TriageLevel.INFO,
        category="general",
        provider="local-kb",
        is_emergency=False,
        otc_and_care_options=[
            "Note when symptoms started, how severe they feel (1–10), and what makes them better or worse.",
            "Check with a pharmacist or primary care clinician before starting any new medication.",
        ],
        questions_for_doctor=[
            "Could my symptoms be related to a common viral issue, lifestyle factor, or a current medication?",
            "What warning signs would mean I should seek urgent or emergency care?",
        ],
        safety_notes=ctx_notes,
        disclaimer=MEDICAL_DISCLAIMER,
    )


def _format_context_block(ctx: Optional[PatientContext]) -> str:
    if not ctx:
        return "None provided."
    parts = []
    if ctx.age_range:
        parts.append(f"Age range: {ctx.age_range}")
    if ctx.duration:
        parts.append(f"Duration: {ctx.duration}")
    if ctx.conditions:
        parts.append(f"Existing conditions: {ctx.conditions}")
    if ctx.allergies:
        parts.append(f"Allergies: {ctx.allergies}")
    if ctx.current_medications:
        parts.append(f"Current medications: {ctx.current_medications}")
    return "; ".join(parts) if parts else "None provided."


def active_llm_provider() -> Tuple[str, Optional[str]]:
    """Determine which optional LLM provider is configured without exposing secrets."""
    pref = os.getenv("MEDICARE_LLM_PROVIDER", "auto").strip().lower()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()

    if pref == "local":
        return "local-kb", None
    if pref == "gemini" and gemini_key:
        return "gemini", gemini_key
    if pref == "openai" and openai_key:
        return "openai", openai_key
    if pref == "auto":
        if gemini_key:
            return "gemini", gemini_key
        if openai_key:
            return "openai", openai_key
    return "local-kb", None


def get_provider_status() -> Dict[str, Any]:
    provider, _ = active_llm_provider()
    return {
        "active_provider": provider,
        "llm_configured": provider != "local-kb",
        "supported_env_vars": [
            "MEDICARE_LLM_PROVIDER (auto | gemini | openai | local)",
            "GEMINI_API_KEY",
            "GEMINI_MODEL (default: gemini-2.5-flash)",
            "OPENAI_API_KEY",
            "OPENAI_MODEL (default: gpt-4o-mini)",
        ],
        "stateless_privacy": True,
        "disclaimer": MEDICAL_DISCLAIMER,
        "quick_topics": QUICK_TOPICS,
    }


async def _call_gemini(api_key: str, payload: MedicareChatIn) -> Optional[str]:
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    contents: List[Dict[str, Any]] = []
    for item in payload.history[-10:]:
        role = "model" if item.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": item.content}]})
    user_text = (
        f"Patient Context: {_format_context_block(payload.patient_context)}\n\n"
        f"User Question: {payload.message}"
    )
    contents.append({"role": "user", "parts": [{"text": user_text}]})

    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 700},
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=body)
        resp.raise_for_status()
        data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return None
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    return text or None


async def _call_openai(api_key: str, payload: MedicareChatIn) -> Optional[str]:
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    messages: List[Dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for item in payload.history[-10:]:
        messages.append({"role": item.role, "content": item.content})
    messages.append(
        {
            "role": "user",
            "content": (
                f"Patient Context: {_format_context_block(payload.patient_context)}\n\n"
                f"User Question: {payload.message}"
            ),
        }
    )
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 700,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            "https://api.openai.com/v1/chat/completions", headers=headers, json=body
        )
        resp.raise_for_status()
        data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        return None
    content = ((choices[0].get("message") or {}).get("content") or "").strip()
    return content or None


async def handle_medicare_chat(payload: MedicareChatIn) -> MedicareChatOut:
    """Process a patient/Medicare question safely using local triage + optional LLM hook."""
    # Always build the deterministic local baseline & red-flag emergency check first
    local_result = _build_local_response(payload)
    if local_result.is_emergency:
        return local_result

    provider, api_key = active_llm_provider()
    if provider == "local-kb" or not api_key:
        return local_result

    try:
        if provider == "gemini":
            llm_text = await _call_gemini(api_key, payload)
        else:
            llm_text = await _call_openai(api_key, payload)
    except Exception:
        # Graceful fallback keeps the assistant reliable without crashing on API errors
        fallback_notes = list(local_result.safety_notes)
        fallback_notes.append(
            f"External AI provider ({provider}) was unreachable; answered using the built-in local knowledge base."
        )
        return local_result.model_copy(update={"safety_notes": fallback_notes})

    if not llm_text:
        return local_result

    return MedicareChatOut(
        reply=llm_text,
        triage_level=local_result.triage_level,
        category=local_result.category,
        provider=provider,
        is_emergency=False,
        otc_and_care_options=local_result.otc_and_care_options,
        questions_for_doctor=local_result.questions_for_doctor,
        safety_notes=local_result.safety_notes,
        disclaimer=MEDICAL_DISCLAIMER,
    )
