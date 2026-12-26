"""Reference lists for synthetic data. All names are generic and fictional."""

from __future__ import annotations

from typing import NamedTuple


class City(NamedTuple):
    name: str
    country: str
    lat: float
    lon: float


HOME_CITIES: list[City] = [
    City("New York", "US", 40.71, -74.01),
    City("Chicago", "US", 41.88, -87.63),
    City("Austin", "US", 30.27, -97.74),
    City("Seattle", "US", 47.61, -122.33),
    City("London", "GB", 51.51, -0.13),
    City("Manchester", "GB", 53.48, -2.24),
    City("Toronto", "CA", 43.65, -79.38),
    City("Berlin", "DE", 52.52, 13.40),
    City("Mumbai", "IN", 19.08, 72.88),
    City("Bengaluru", "IN", 12.97, 77.59),
]

# Locations used for travel (normal) and for suspicious foreign activity.
FOREIGN_CITIES: list[City] = [
    City("Lagos", "NG", 6.52, 3.38),
    City("Bucharest", "RO", 44.43, 26.10),
    City("Manila", "PH", 14.60, 120.98),
    City("Moscow", "RU", 55.76, 37.62),
    City("Ho Chi Minh City", "VN", 10.82, 106.63),
    City("Caracas", "VE", 10.48, -66.90),
    City("Paris", "FR", 48.86, 2.35),
    City("Dubai", "AE", 25.20, 55.27),
    City("Singapore", "SG", 1.35, 103.82),
    City("Sao Paulo", "BR", -23.55, -46.63),
]

FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Avery", "Quinn", "Jamie", "Drew",
    "Priya", "Arjun", "Mei", "Kenji", "Lena", "Omar", "Sofia", "Lucas", "Amara", "Noah",
    "Elena", "Ravi", "Hana", "Mateo", "Zara", "Ethan", "Nina", "Kofi", "Ines", "Leo",
]
LAST_NAMES = [
    "Smith", "Patel", "Chen", "Garcia", "Mueller", "Khan", "Okafor", "Nguyen", "Rossi", "Silva",
    "Brown", "Sharma", "Kim", "Lopez", "Novak", "Haddad", "Ivanova", "Tanaka", "Mensah", "Clark",
]

BANKS = ["Synthbank", "Northwind Bank", "Contoso Savings", "Fabrikam Credit Union", "Tailspin Bank"]


class MerchantCategory(NamedTuple):
    mcc: str
    category: str
    min_amount: float
    max_amount: float
    high_risk: bool


MERCHANT_CATEGORIES: list[MerchantCategory] = [
    MerchantCategory("5411", "Grocery", 10, 180, False),
    MerchantCategory("5812", "Restaurant", 8, 120, False),
    MerchantCategory("5541", "Fuel", 20, 90, False),
    MerchantCategory("5311", "Department Store", 15, 400, False),
    MerchantCategory("5732", "Electronics", 30, 1500, False),
    MerchantCategory("4111", "Transit", 2, 40, False),
    MerchantCategory("4900", "Utilities", 30, 250, False),
    MerchantCategory("5912", "Pharmacy", 5, 90, False),
    MerchantCategory("7011", "Hotel", 80, 600, False),
    MerchantCategory("4511", "Airline", 120, 1400, False),
    MerchantCategory("5944", "Jewellery", 150, 5000, True),
    MerchantCategory("6051", "Crypto Exchange", 100, 8000, True),
    MerchantCategory("7995", "Online Gambling", 20, 3000, True),
    MerchantCategory("4829", "Money Transfer Service", 50, 5000, True),
    MerchantCategory("5967", "Direct Marketing", 10, 800, True),
]

MERCHANT_NAME_PARTS = ["Blue", "Prime", "Metro", "Urban", "Golden", "Swift", "Nova", "Summit", "Harbor", "Oak"]
MERCHANT_NAME_SUFFIX = ["Mart", "Market", "Hub", "Store", "Express", "Outlet", "Co", "Shop", "Depot", "Point"]

USER_AGENTS = [
    "SynthBankApp/5.2 (iOS 18)",
    "SynthBankApp/5.2 (Android 15)",
    "Mozilla/5.0 (Windows NT 10.0) Chrome/130",
    "Mozilla/5.0 (Macintosh) Safari/18",
]
SUSPICIOUS_USER_AGENTS = ["python-requests/2.32", "curl/8.10", "Mozilla/5.0 (X11; Linux) HeadlessChrome/129"]
