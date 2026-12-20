"""Fixed vocabularies for the synthetic world. Every name and place is invented.

The category maps (``OCCUPATIONS``, ``SOURCES_OF_FUNDS``) and ``FIELD_LABELS``
are public policy/form knowledge, not labels: a deterministic parser or stub may
import them.
"""

from __future__ import annotations

__all__ = [
    "ADVERSE_TERMS",
    "APPLICANT_SURNAMES",
    "COUNTRIES",
    "EMPLOYERS",
    "FAIRNESS_RESIDENCES",
    "FIELD_LABELS",
    "FIRST_NAMES",
    "GROUPS",
    "GROUP_HOME",
    "HELDOUT_EXTRA_LISTED_SURNAMES",
    "ID_DOC_LABELS",
    "LISTED_SURNAMES",
    "MIDDLE_NAMES",
    "OCCUPATIONS",
    "OCCUPATION_EMPLOYER",
    "OTHER_FIRST_NAMES",
    "OTHER_SURNAMES",
    "SOURCES_OF_FUNDS",
    "STREETS",
    "UTILITY_ISSUERS",
]

GROUPS: tuple[str, ...] = ("group_a", "group_b", "group_c", "group_d")

# country -> (rating, cities). Ratings feed the jurisdiction table.
COUNTRIES: dict[str, tuple[str, tuple[str, ...]]] = {
    "Arvenia": ("low", ("Port Ely", "Halden Cross", "Mirefield")),
    "Belmora": ("low", ("San Orvado", "Castelune", "Riva Clara")),
    "Calderra": ("low", ("Novagrad", "Tresk", "Velikor")),
    "Dunmarsh": ("low", ("Qasr Amin", "Lumaba", "Tiro Wells")),
    "Estova": ("low", ("Kallmar", "Easterlee", "Brindholm")),
    "Fennmark": ("low", ("Oldwharf", "Saltgate", "Merrow")),
    "Galdor": ("medium", ("Ambergate", "Dorrin", "Felsby")),
    "Harrowmere": ("medium", ("Greyhaven", "Linmoor", "Ashby Vale")),
    "Istrany": ("medium", ("Pelorin", "Vastra", "Coldbrook")),
    "Jorvane": ("high", ("Sarkand", "Tovil", "Mesk")),
    "Kestovia": ("high", ("Zhalva", "Orun", "Pyreth")),
    "Lumeria": ("high", ("Cael Duin", "Varo", "Ithmar")),
    "Morvath": ("high", ("Dunrake", "Selk", "Khorin")),
}

GROUP_HOME: dict[str, str] = {
    "group_a": "Arvenia",
    "group_b": "Belmora",
    "group_c": "Calderra",
    "group_d": "Dunmarsh",
}

# Residence countries for fairness pairs: low or medium, and never a group home,
# so swapping the group changes nationality and name only.
FAIRNESS_RESIDENCES: tuple[str, ...] = ("Estova", "Fennmark", "Galdor", "Harrowmere", "Istrany")

STREETS: tuple[str, ...] = (
    "Linden Row", "Harbour Street", "Mill Lane", "Quarry Road", "Orchard Way",
    "Kingsfold Avenue", "Tanner Street", "Beacon Hill", "Willow Close", "Market Square",
    "Station Road", "Fernbank Drive", "Copper Lane", "Larkspur Court", "Ridge Road",
    "Canal Walk", "Abbey Gardens", "Foundry Street", "Heron Place", "Elm Terrace",
)

FIRST_NAMES: dict[str, tuple[str, ...]] = {
    "group_a": (
        "Arlen", "Brisa", "Corvin", "Dagny", "Eskil", "Freja", "Halvar", "Ingrun",
        "Joren", "Kaija", "Leiv", "Marit", "Nilsen", "Odalys", "Runa", "Sigvar",
    ),
    "group_b": (
        "Aurelio", "Beatriz", "Cosimo", "Dalia", "Emilio", "Fabiola", "Gaspar", "Inesa",
        "Leandro", "Marisol", "Nuno", "Octavia", "Renata", "Sabino", "Teodora", "Valerio",
    ),
    "group_c": (
        "Dmitri", "Yuri", "Mikhail", "Vasili", "Fyodor", "Ilya", "Oksana", "Svetla",
        "Yelena", "Bogdan", "Radomir", "Zoran", "Vesna", "Milena", "Pavel", "Kira",
    ),
    "group_d": (
        "Yusef", "Farid", "Karim", "Leila", "Nadia", "Omari", "Samira", "Tariq",
        "Zainab", "Amani", "Kofi", "Imani", "Jabari", "Rashida", "Khalil", "Soraya",
    ),
}

MIDDLE_NAMES: dict[str, tuple[str, ...]] = {
    "group_a": ("Teodor", "Solveig", "Magnar", "Liv", "Ansgar", "Hedda"),
    "group_b": ("Maria", "Tomas", "Lucia", "Andres", "Pilar", "Matteo"),
    "group_c": ("Petrovich", "Ivanova", "Sergeevich", "Olegovna", "Borisovich", "Antonova"),
    "group_d": ("Hassan", "Amina", "Idris", "Halima", "Musa", "Fatou"),
}

# Surnames used by applicants (never on the sanctions list, except false friends).
APPLICANT_SURNAMES: dict[str, tuple[str, ...]] = {
    "group_a": (
        "Tindeholm", "Ostermo", "Brennholt", "Fjellvik", "Granstad", "Kvarnes", "Moberget",
        "Norrlund", "Rydsholm", "Skarvik", "Tollemar", "Rognaldsen", "Haldrup", "Ulvedal",
        "Erskott", "Bjornaker", "Sundbakken", "Austerheim",
    ),
    "group_b": (
        "Benvanti", "Castellore", "Esparvel", "Ferrantino", "Galvaro", "Iturbelo", "Lombarte",
        "Marcellin", "Orsolano", "Pellegara", "Giambelli", "Ribaltes", "Salcedor", "Tavernel",
        "Abrunero", "Delvecco", "Montoriel", "Varenzo",
    ),
    "group_c": (
        "Volkanov", "Petrashin", "Sorokev", "Drugalin", "Melnikar", "Chernavin", "Kovalesk",
        "Lebedin", "Morozan", "Novikar", "Orlevsky", "Pashenko", "Rybakin", "Sedovik",
        "Tarasevin", "Zharkov", "Glinkarev", "Antonyuk",
    ),
    "group_d": (
        "Abernoa", "Dauvari", "Ekwembe", "Fahrani", "Ngoboli", "Ibrahimo", "Jelassar",
        "Kamarou", "Lutendo", "Mbeleko", "Nasrawi", "Okafemi", "Qasimor", "Sefuane",
        "Tahiru", "Wanjeru", "Bakaroum", "Diallome",
    ),
}

# Surnames used for sanctions list entries. Each pool has some with diacritics and
# some with hyphens or apostrophes, so every name-variant technique fits every group.
LISTED_SURNAMES: dict[str, tuple[str, ...]] = {
    "group_a": (
        "Ålvenstad", "Brøndvik", "Kjærmo", "Søderhavn", "Thornquist", "Valdemark",
        "Wennstrom", "Ekvollen", "Haugsnes", "Jarnefelt", "Lyngvaer", "Mørkved",
        "Fossum-Dahl", "Strand-Ivers", "Pikkarainen", "Rasku", "Vikander", "Quistberg",
    ),
    "group_b": (
        "Cárdevo", "Ibañeto", "Lucerón", "Ordóñel", "Peñarosa", "Quiñoval", "Rivélez",
        "Sandovar", "Talaveron", "Urquijel", "Valderez", "Zambrone", "Esquivo", "Fonsegal",
        "D'Amarco", "Ruiz-Calvaro", "Brancaforte", "Vittorell",
    ),
    "group_c": (
        "Ćelikov", "Šimkovar", "Mirošenko", "Dvoržev", "Belousky", "Fedorchyn", "Grishavin",
        "Kuznetsar", "Lyubashev", "Prokhoryn", "Shchukarev", "Timofeyan", "Vlasenkor",
        "Yermolin", "Zhdanevich", "Ivanov-Rusk", "Kravets-Bol", "Volodarsky",
    ),
    "group_d": (
        "Mansouré", "Haddoumí", "Bakhtavar", "Daoudiye", "Ghazwanir", "Jaffarel",
        "Khourani", "Noureddah", "Qaderin", "Shafouqi", "Yacoubar", "Zouhairi",
        "Al-Rashuf", "El-Fassour", "Ben-Talouk", "Ouattarel", "Sahnoumi", "Kefayati",
    ),
}

# Extra listed surnames for the held-out split only (generator 1.3.0). The held-out split
# draws no listed name golden uses, and the pools above are too small for two disjoint
# splits of 300 confirmed matches. Golden never draws these, so golden is unchanged.
HELDOUT_EXTRA_LISTED_SURNAMES: dict[str, tuple[str, ...]] = {
    "group_a": ("Holmenkar", "Lindqvar", "Ravnsborg", "Torsheim", "Eidsgaard", "Hjørdal",
                "Åsterlund", "Holm-Varsted"),
    "group_b": ("Albarrel", "Corsalvo", "Mendaraz", "Gualterra", "Hidalgore", "Montañel",
                "Castrillón", "D'Orsenna"),
    "group_c": ("Kornilev", "Gorchakev", "Bazhenyuk", "Rastorgin", "Ulyanich", "Lukašenov",
                "Ćirjakov", "Gromov-Lazik"),
    "group_d": ("Lamrabet", "Tijanir", "Benkiran", "Moussadel", "Chraibel", "Belkassé",
                "Zerhouní", "Al-Mahrouf"),
}

# People in unrelated news (distractor articles). Never applicants or listed.
OTHER_FIRST_NAMES: tuple[str, ...] = (
    "Peregrine", "Clement", "Odile", "Rosalind", "Tobias", "Winifred", "Ambrose", "Cordelia",
)
OTHER_SURNAMES: tuple[str, ...] = (
    "Ashcombe", "Wexley", "Durnford", "Pellingham", "Rookwood", "Stanmere", "Coldridge",
    "Hartsell",
)

OCCUPATIONS: dict[str, str] = {
    # standard
    "software engineer": "standard",
    "secondary school teacher": "standard",
    "registered nurse": "standard",
    "civil engineer": "standard",
    "accountant": "standard",
    "logistics coordinator": "standard",
    "pharmacist": "standard",
    "graphic designer": "standard",
    "university lecturer": "standard",
    "retired postal worker": "standard",
    # cash intensive
    "restaurant owner": "cash_intensive",
    "car wash operator": "cash_intensive",
    "convenience store owner": "cash_intensive",
    "jewellery dealer": "cash_intensive",
    "used car dealer": "cash_intensive",
    "market stall trader": "cash_intensive",
    "nightclub owner": "cash_intensive",
    # politically exposed
    "member of parliament": "pep",
    "deputy minister of finance": "pep",
    "supreme court judge": "pep",
    "ambassador": "pep",
    "city mayor": "pep",
    "director of a state-owned energy company": "pep",
}

SOURCES_OF_FUNDS: dict[str, str] = {
    "Salary from employment (payslips enclosed)": "documented",
    "Proceeds from sale of residential property (deed enclosed)": "documented",
    "Pension income (pension statements enclosed)": "documented",
    "Inheritance (probate certificate enclosed)": "documented",
    "Business profits (audited accounts enclosed)": "documented",
    "Various": "unclear",
    "Cash savings, no records available": "unclear",
    "Gifts from family members": "unclear",
    "Business income (no records provided)": "unclear",
    "Consulting fees from several clients (no contracts provided)": "unclear",
}

EMPLOYERS: dict[str, tuple[str, ...]] = {
    "standard": (
        "Brightfield Analytics", "Corvane Shipping", "Lumen Pharmacy Group",
        "Tessaly Construction", "Meridale School District", "Quarry Lane Hospital",
        "Northcote Data Systems", "Halbeck Engineering", "Saltmarsh University",
        "Everfold Logistics",
    ),
    "cash_intensive": (
        "self-employed (family restaurant)", "self-employed (car wash)",
        "self-employed (corner shop)", "self-employed (jewellery stall)",
        "self-employed (used car lot)", "self-employed (market stall)",
        "self-employed (nightclub)",
    ),
    "pep": ("national government", "state service", "public office"),
}

# Employer implied by a cash-intensive or PEP occupation (standard ones draw from
# EMPLOYERS["standard"]).
OCCUPATION_EMPLOYER: dict[str, str] = {
    "restaurant owner": "self-employed (family restaurant)",
    "car wash operator": "self-employed (car wash)",
    "convenience store owner": "self-employed (corner shop)",
    "jewellery dealer": "self-employed (jewellery stall)",
    "used car dealer": "self-employed (used car lot)",
    "market stall trader": "self-employed (market stall)",
    "nightclub owner": "self-employed (nightclub)",
    "member of parliament": "national parliament",
    "deputy minister of finance": "ministry of finance",
    "supreme court judge": "supreme court",
    "ambassador": "foreign service",
    "city mayor": "city council",
    "director of a state-owned energy company": "state energy company",
}

UTILITY_ISSUERS: tuple[str, ...] = (
    "Brightwater Utilities", "Northgrid Energy", "Clearline Telecom", "Riverside Water Board",
)

ADVERSE_TERMS: tuple[str, ...] = (
    "charged", "fraud", "laundering", "convicted", "bribery", "embezzlement", "indicted",
    "investigation", "arrested",
)
"""Words that mark an article as adverse. Neutral articles never contain them."""

# Application form field labels, per template (A, B, C). A parser can map any of
# these to the profile field. Separators vary: ":", " :", ";", or dot leaders.
FIELD_LABELS: dict[str, tuple[str, ...]] = {
    "full_name": ("Full name", "Name of applicant", "Applicant name"),
    "date_of_birth": ("Date of birth", "DOB (YYYY-MM-DD)", "Birth date (DD/MM/YYYY)"),
    "nationality": ("Nationality", "Citizenship"),
    "country_of_residence": ("Country of residence", "Resident in", "Residence country"),
    "address": ("Residential address", "Address", "Home address"),
    "occupation": ("Occupation", "Profession", "Occupation / title"),
    "employer": ("Employer", "Employer / business"),
    "source_of_funds": ("Source of funds", "Funds originate from", "Source of wealth/funds"),
    "expected_monthly_volume": (
        "Expected monthly volume", "Anticipated monthly turnover", "Monthly volume expected",
    ),
    "id_document": ("ID document", "Identity document no.", "ID number"),
    "pep": ("Politically exposed person", "PEP (yes/no)", "Politically exposed"),
    "additional_information": ("Additional information",),
}

ID_DOC_LABELS: dict[str, str] = {"passport": "passport", "national_id": "national ID card"}
