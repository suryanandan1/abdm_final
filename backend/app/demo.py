"""
Demo data: the three simulated hospitals, their staff, the demo patients and the simulated ABHA registry.

Used by init_db.py --demo, the seed scripts and app/hip.py (registry of ABHA accounts).
"""
from datetime import date

PRIMARY = "CGH"   # the hospital the first admin belongs to

# Hospital code -> details
HOSPITALS = {
    "CGH": {"name": "City General Hospital", "city": "Mumbai", "state": "Maharashtra", "facility_type": "Hospital",
            "hip_id": "SIM_HIP_CGH", "hiu_id": "SIM_HIU_CGH"},
    "GVH": {"name": "Green Valley Multispeciality Hospital", "city": "Bengaluru", "state": "Karnataka",
            "facility_type": "Hospital", "address": "14 Lake View Road, Indiranagar", "pincode": "560038",
            "phone": "080-41000000", "hip_id": "SIM_HIP_GVH", "hiu_id": "SIM_HIU_GVH"},
    "RMC": {"name": "Riverside Medical Centre", "city": "New Delhi", "state": "Delhi", "facility_type": "Hospital",
            "address": "7 Yamuna Marg, Civil Lines", "pincode": "110054", "phone": "011-42000000",
            "hip_id": "SIM_HIP_RMC", "hiu_id": "SIM_HIU_RMC"},
}

# Staff of the other two hospitals: (username, full name, role, doctor details or None)
STAFF = {
    "GVH": [
        ("gvh.admin", "Green Valley Administrator", "hospital_admin", None),
        ("gvh.shetty", "Dr. Kiran Shetty", "doctor",
         {"registration_number": "KMC-61204", "specialization": "Cardiology", "qualification": "MBBS, MD, DM",
          "department": "Cardiology"}),
        ("gvh.kulkarni", "Dr. Neha Kulkarni", "doctor",
         {"registration_number": "KMC-58817", "specialization": "Endocrinology", "qualification": "MBBS, MD",
          "department": "Medicine"}),
        ("gvh.reception", "Ravi Gowda", "receptionist", None),
        ("gvh.hims", "Sanjay Murthy", "health_info_staff", None),
    ],
    "RMC": [
        ("rmc.admin", "Riverside Administrator", "hospital_admin", None),
        ("rmc.malhotra", "Dr. Vikram Malhotra", "doctor",
         {"registration_number": "DMC-70452", "specialization": "General Medicine", "qualification": "MBBS, MD",
          "department": "Medicine"}),
        ("rmc.sheikh", "Dr. Fatima Sheikh", "doctor",
         {"registration_number": "DMC-66930", "specialization": "Pulmonology", "qualification": "MBBS, MD",
          "department": "Chest Medicine"}),
        ("rmc.reception", "Pooja Arora", "receptionist", None),
        ("rmc.hims", "Neelam Bhatia", "health_info_staff", None),
    ],
}

# Demo patients and the hospitals where each one is registered
PEOPLE = [
    {"full_name": "Surya Prakash", "gender": "M", "date_of_birth": date(1990, 5, 14), "mobile": "9845012345",
     "city": "Bengaluru", "state": "Karnataka", "abha_address": "surya@abdm", "abha_number": "91100000000001",
     "hospitals": ["CGH", "GVH", "RMC"]},
    {"full_name": "Ramesh Kumar", "gender": "M", "date_of_birth": date(1978, 4, 12), "mobile": "9876543210",
     "city": "Mumbai", "state": "Maharashtra", "abha_address": "ramesh.kumar@abdm", "abha_number": "91100000000002",
     "hospitals": ["CGH", "GVH"]},
    {"full_name": "Sita Devi", "gender": "F", "date_of_birth": date(1985, 9, 3), "mobile": "9123456780",
     "city": "Pune", "state": "Maharashtra", "abha_address": "sita.devi@abdm", "abha_number": "91100000000003",
     "hospitals": ["CGH", "RMC"]},
    {"full_name": "Arjun Singh", "gender": "M", "date_of_birth": date(2012, 1, 25), "mobile": "9988776655",
     "city": "Nagpur", "state": "Maharashtra", "abha_address": "arjun.singh@abdm", "abha_number": "91100000000004",
     "hospitals": ["CGH"]},
    {"full_name": "Meera Nair", "gender": "F", "date_of_birth": date(1972, 11, 2), "mobile": "9447011223",
     "city": "Bengaluru", "state": "Karnataka", "abha_address": "meera.nair@abdm", "abha_number": "91100000000005",
     "hospitals": ["GVH", "RMC"]},
    {"full_name": "Farhan Ali", "gender": "M", "date_of_birth": date(1965, 7, 19), "mobile": "9900112233",
     "city": "Bengaluru", "state": "Karnataka", "abha_address": "farhan.ali@abdm", "abha_number": "91100000000006",
     "hospitals": ["GVH"]},
    {"full_name": "Lakshmi Iyer", "gender": "F", "date_of_birth": date(1958, 3, 8), "mobile": "9810022334",
     "city": "New Delhi", "state": "Delhi", "abha_address": "lakshmi.iyer@abdm", "abha_number": "91100000000007",
     "hospitals": ["RMC"]},
]


# ABHA accounts known to the simulated ABDM for patients registered later by hand (not created by init_db --demo).
EXTRA_ABHA = [
    {"full_name": "Priya Sharma", "gender": "F", "date_of_birth": date(1995, 3, 21), "abha_address": "priya.sharma@abdm",
     "abha_number": "91100000000008"},
    {"full_name": "Vikram Rao", "gender": "M", "date_of_birth": date(1982, 8, 9), "abha_address": "vikram.rao@abdm",
     "abha_number": "91100000000009"},
    {"full_name": "Anjali Gupta", "gender": "F", "date_of_birth": date(1978, 12, 2), "abha_address": "anjali.gupta@abdm",
     "abha_number": "91100000000010"},
]


# 100 more synthetic patients (scripts/seed_more_patients.py registers them and records their visits).
# The first ONE_TIME_COUNT visit one hospital once; the rest are frequent visitors (7-9 visits, different purposes).
ONE_TIME_COUNT = 75
_PLACES = {"CGH": ("Mumbai", "Maharashtra", "400"), "GVH": ("Bengaluru", "Karnataka", "560"),
           "RMC": ("New Delhi", "Delhi", "110")}
_MALE = ["Aarav", "Vivaan", "Aditya", "Arjun", "Rohan", "Karan", "Rahul", "Vikas", "Manoj", "Suresh", "Deepak", "Amit",
         "Nikhil", "Harish", "Gopal", "Imran", "Joseph", "Sandeep", "Tarun", "Yash", "Ankit", "Prakash", "Rajesh", "Sameer"]
_FEMALE = ["Ananya", "Diya", "Isha", "Kavya", "Neha", "Pooja", "Riya", "Sneha", "Swati", "Divya", "Lata", "Rekha",
           "Sunita", "Geeta", "Fatima", "Mary", "Nandini", "Shalini", "Tanvi", "Asha", "Bhavna", "Jyoti", "Meena", "Usha"]
_SURNAMES = ["Agarwal", "Bose", "Chopra", "Desai", "Fernandes", "Ghosh", "Gupta", "Jain", "Joshi", "Kapoor", "Khan",
             "Kulkarni", "Menon", "Mishra", "Naidu", "Patel", "Pillai", "Rao", "Reddy", "Saxena", "Shah", "Sinha",
             "Thakur", "Verma", "Yadav"]
_STREETS = ["MG Road", "Station Road", "Park Street", "Lake View", "Gandhi Nagar", "Nehru Colony", "Civil Lines",
            "Shivaji Path", "Temple Street", "Market Road"]


def _generated_people() -> list[dict]:
    """Make 100 random (but always the same) people: the random generator starts from a fixed seed (2026)."""
    import random
    rng = random.Random(2026)
    people = []
    used_names = set()
    hospitals = list(_PLACES)   # ["CGH", "GVH", "RMC"]

    for i in range(100):
        # 1. Pick a name that was not used yet
        while True:
            gender = rng.choice("MF")
            if gender == "M":
                first = rng.choice(_MALE)
            else:
                first = rng.choice(_FEMALE)
            last = rng.choice(_SURNAMES)
            if (first, last) not in used_names:
                used_names.add((first, last))
                break

        # 2. Home hospital in turn: CGH, GVH, RMC, CGH, ...
        home = hospitals[i % 3]
        city, state, pin = _PLACES[home]
        dob = date(rng.randint(1950, 2015), rng.randint(1, 12), rng.randint(1, 28))
        address_line = f"{rng.randint(1, 250)}, {rng.choice(_STREETS)}"
        pincode = f"{pin}{rng.randint(1, 99):03d}"

        if i < ONE_TIME_COUNT:
            group = "one_time"
        else:
            group = "frequent"

        people.append({
            "full_name": f"{first} {last}",
            "gender": gender,
            "date_of_birth": dob,
            "mobile": f"7{i + 300000000:09d}",
            "address_line": address_line,
            "city": city,
            "state": state,
            "pincode": pincode,
            "abha_address": f"{first}.{last}{i + 11}@abdm".lower(),
            "abha_number": f"911000000{i + 11:05d}",
            "home": home,
            "group": group,
        })
    return people


GENERATED = _generated_people()


def abha_accounts() -> dict[str, dict]:
    """Simulated ABHA accounts (ABDM's registry): {abha_address: details}.

    The extra KYC fields are what ABDM shares as the patient's profile when they approve a hospital's
    request for their basic details.
    """
    accounts = {}
    for p in PEOPLE + EXTRA_ABHA + GENERATED:
        accounts[p["abha_address"]] = {
            "name": p["full_name"],
            "gender": p["gender"],
            "yearOfBirth": p["date_of_birth"].year,
            "abhaNumber": p["abha_number"],
            "dateOfBirth": p["date_of_birth"].isoformat(),
            "mobile": p.get("mobile"),
            "city": p.get("city"),
            "state": p.get("state"),
            "address": p.get("address_line"),
            "pincode": p.get("pincode"),
        }
    return accounts
