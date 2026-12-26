"""Deterministic synthetic banking data generator.

Produces customers, accounts, cards, merchants, beneficiaries, customer login
events and transactions, with labelled fraud scenarios injected into a recent
"fraud window". All identifiers, names, emails (example.com), phone numbers
(555 range) and IP addresses (private/documentation ranges) are fictional.

Determinism: every random draw comes from one ``random.Random(seed)`` and the
anchor date is fixed in the config, so the same config produces the same data.
"""

from __future__ import annotations

import csv
import math
import random
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from models.enums import (
    AccountStatus,
    AccountType,
    CardStatus,
    CardType,
    CustomerSegment,
    FraudPattern,
    KycStatus,
    LoginOutcome,
    TransactionChannel,
    TransactionStatus,
    TransactionType,
)
from services.synthetic_data.catalog import (
    BANKS,
    FIRST_NAMES,
    FOREIGN_CITIES,
    HOME_CITIES,
    LAST_NAMES,
    MERCHANT_CATEGORIES,
    MERCHANT_NAME_PARTS,
    MERCHANT_NAME_SUFFIX,
    SUSPICIOUS_USER_AGENTS,
    USER_AGENTS,
    City,
)
from services.synthetic_data.config import GeneratorConfig

Row = dict[str, Any]

# Average spend scale by segment (USD).
_SEGMENT_SCALE = {
    CustomerSegment.STUDENT: 35.0,
    CustomerSegment.RETAIL: 70.0,
    CustomerSegment.PREMIUM: 180.0,
    CustomerSegment.BUSINESS: 400.0,
}
_TRAVEL_CITIES = [c for c in FOREIGN_CITIES if c.country in {"FR", "AE", "SG"}]
_RISKY_CITIES = [c for c in FOREIGN_CITIES if c.country not in {"FR", "AE", "SG"}]
_EVERYDAY_MCCS = {"5411", "5812", "5541", "5311", "5912", "4111"}


@dataclass
class _Profile:
    customer_id: str
    index: int
    home: City
    segment: CustomerSegment
    scale: float
    daily_rate: float
    device_id: str
    ip_address: str
    user_agent: str
    account_id: str
    account_number: str
    debit_card_id: str
    credit_card_id: str | None
    beneficiary_ids: list[str] = field(default_factory=list)


@dataclass
class GeneratedDataset:
    config: GeneratorConfig
    customers: list[Row]
    accounts: list[Row]
    cards: list[Row]
    merchants: list[Row]
    beneficiaries: list[Row]
    transactions: list[Row]
    login_events: list[Row]

    def tables(self) -> dict[str, list[Row]]:
        """Tables in foreign-key-safe insert order."""
        return {
            "customers": self.customers,
            "accounts": self.accounts,
            "cards": self.cards,
            "merchants": self.merchants,
            "beneficiaries": self.beneficiaries,
            "transactions": self.transactions,
            "customer_login_events": self.login_events,
        }

    def summary(self) -> dict[str, Any]:
        patterns = Counter(t["fraud_pattern"].value for t in self.transactions)
        return {
            "seed": self.config.seed,
            **{name: len(rows) for name, rows in self.tables().items()},
            "fraud_transactions": sum(1 for t in self.transactions if t["is_fraud_label"]),
            "fraud_patterns": dict(sorted(patterns.items())),
        }

    def to_csv(self, directory: Path) -> list[Path]:
        directory.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for name, rows in self.tables().items():
            path = directory / f"{name}.csv"
            with path.open("w", newline="", encoding="utf-8") as fh:
                if rows:
                    writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                    writer.writeheader()
                    for row in rows:
                        writer.writerow({k: _csv_value(v) for k, v in row.items()})
            written.append(path)
        return written


def _csv_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if value is None:
        return ""
    return value


def _money(value: float) -> Decimal:
    return Decimal(str(round(max(value, 1.0), 2))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class SyntheticDataGenerator:
    def __init__(self, config: GeneratorConfig | None = None) -> None:
        self.cfg = config or GeneratorConfig()
        self.rng = random.Random(self.cfg.seed)
        self.end = self.cfg.end_date
        self.start = self.end - timedelta(days=self.cfg.days)
        self.fraud_start = self.end - timedelta(days=self.cfg.fraud_window_days)

        self.customers: list[Row] = []
        self.accounts: list[Row] = []
        self.cards: list[Row] = []
        self.merchants: list[Row] = []
        self.beneficiaries: list[Row] = []
        self.login_events: list[Row] = []
        self._txns: list[Row] = []
        self.profiles: list[_Profile] = []
        self._beneficiary_seq = 0
        self._beneficiary_index: dict[tuple[str, str], Row] = {}

    # ------------------------------------------------------------------ helpers
    def _uuid(self) -> str:
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

    def _device(self) -> str:
        return f"DEV-{self.rng.getrandbits(48):012x}"

    def _poisson(self, lam: float) -> int:
        threshold, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= self.rng.random()
            if p <= threshold:
                return k
            k += 1

    def _jitter(self, city: City) -> tuple[float, float]:
        return (
            round(city.lat + self.rng.uniform(-0.05, 0.05), 5),
            round(city.lon + self.rng.uniform(-0.05, 0.05), 5),
        )

    def _time_on(self, day: datetime, start_hour: int = 7, end_hour: int = 22) -> datetime:
        return day + timedelta(seconds=self.rng.randint(start_hour * 3600, end_hour * 3600 - 1))

    def _merchants_by(self, *, high_risk: bool | None = None, country: str | None = None) -> list[Row]:
        result = self.merchants
        if high_risk is not None:
            result = [m for m in result if m["is_high_risk"] == high_risk]
        if country is not None:
            result = [m for m in result if m["country"] == country]
        return result

    # --------------------------------------------------------------- entities
    def _merchant_row(self, seq: int, cat_index: int, city: City, name: str | None = None) -> Row:
        cat = MERCHANT_CATEGORIES[cat_index]
        return {
            "id": f"MER-{seq:05d}",
            "name": name
            or f"{self.rng.choice(MERCHANT_NAME_PARTS)} {cat.category} {self.rng.choice(MERCHANT_NAME_SUFFIX)}",
            "mcc": cat.mcc,
            "category": cat.category,
            "country": city.country,
            "city": city.name,
            "is_high_risk": cat.high_risk,
        }

    def _build_merchants(self) -> None:
        seq = 0
        for i in range(self.cfg.num_merchants):
            cat_index = i % len(MERCHANT_CATEGORIES)
            if MERCHANT_CATEGORIES[cat_index].high_risk:
                city = self.rng.choice(_RISKY_CITIES + HOME_CITIES[:3])
            elif self.rng.random() < 0.15:
                city = self.rng.choice(FOREIGN_CITIES)
            else:
                city = self.rng.choice(HOME_CITIES)
            seq += 1
            self.merchants.append(self._merchant_row(seq, cat_index, city))
        # Guarantee everyday merchants in every home city and travel city.
        for city in HOME_CITIES + FOREIGN_CITIES:
            for cat_index in range(4):
                seq += 1
                self.merchants.append(
                    self._merchant_row(seq, cat_index, city, f"{city.name} {MERCHANT_CATEGORIES[cat_index].category}")
                )

    def _add_beneficiary(
        self,
        customer_id: str,
        added_on: datetime,
        *,
        name: str | None = None,
        account_number: str | None = None,
        country: str = "US",
        bank: str | None = None,
        internal_account_id: str | None = None,
    ) -> Row:
        account_number = account_number or f"EXT{self.rng.randint(10**11, 10**12 - 1)}"
        key = (customer_id, account_number)
        if key in self._beneficiary_index:
            return self._beneficiary_index[key]
        self._beneficiary_seq += 1
        row = {
            "id": f"BEN-{self._beneficiary_seq:06d}",
            "customer_id": customer_id,
            "name": name or f"{self.rng.choice(FIRST_NAMES)} {self.rng.choice(LAST_NAMES)}",
            "account_number": account_number,
            "bank_name": bank or self.rng.choice(BANKS),
            "country": country,
            "internal_account_id": internal_account_id,
            "added_on": added_on,
            "is_blocked": False,
        }
        self._beneficiary_index[key] = row
        self.beneficiaries.append(row)
        return row

    def _card_row(self, card_id: str, cid: str, acc_id: str, ctype: CardType, seg: CustomerSegment) -> Row:
        network = self.rng.choice(["VISA", "MASTERCARD"])
        prefix = "4" if network == "VISA" else "5"
        return {
            "id": card_id,
            "customer_id": cid,
            "account_id": acc_id,
            "masked_pan": f"{prefix}{'*' * 11}{self.rng.randint(1000, 9999)}",
            "card_type": ctype,
            "network": network,
            "status": CardStatus.ACTIVE,
            "daily_limit": _money(_SEGMENT_SCALE[seg] * 30),
            "expires_on": date(self.end.year + self.rng.randint(1, 4), self.rng.randint(1, 12), 28),
        }

    def _build_customers(self) -> None:
        segments = list(_SEGMENT_SCALE)
        seg_weights = [0.15, 0.6, 0.15, 0.1]
        for i in range(1, self.cfg.num_customers + 1):
            cid = f"CUST-{i:06d}"
            first, last = self.rng.choice(FIRST_NAMES), self.rng.choice(LAST_NAMES)
            home = self.rng.choice(HOME_CITIES)
            segment = self.rng.choices(segments, seg_weights)[0]
            since = (self.start - timedelta(days=self.rng.randint(120, 3650))).date()
            age = self.rng.randint(18, 25) if segment == CustomerSegment.STUDENT else self.rng.randint(19, 80)
            self.customers.append(
                {
                    "id": cid,
                    "full_name": f"{first} {last}",
                    "email": f"{first.lower()}.{last.lower()}.{i}@example.com",
                    "phone": f"+1-555-{self.rng.randint(100, 999)}-{self.rng.randint(1000, 9999)}",
                    "date_of_birth": date(self.end.year - age, self.rng.randint(1, 12), self.rng.randint(1, 28)),
                    "home_country": home.country,
                    "home_city": home.name,
                    "segment": segment,
                    "kyc_status": self.rng.choices(
                        [KycStatus.VERIFIED, KycStatus.PENDING, KycStatus.EXPIRED], [0.9, 0.05, 0.05]
                    )[0],
                    "customer_since": since,
                    "is_synthetic_mule": False,
                }
            )

            primary_type = (
                AccountType.BUSINESS
                if segment == CustomerSegment.BUSINESS
                else self.rng.choice([AccountType.SAVINGS, AccountType.CURRENT])
            )
            account_ids: list[str] = []
            for n in range(1 + int(self.rng.random() < 0.3)):
                acc_id = f"ACC-{i:06d}-{n + 1}"
                account_ids.append(acc_id)
                self.accounts.append(
                    {
                        "id": acc_id,
                        "customer_id": cid,
                        "account_number": f"SYN{i:08d}{n + 1:02d}",
                        "account_type": primary_type if n == 0 else AccountType.SAVINGS,
                        "currency": "USD",
                        "balance": _money(self.rng.uniform(200, _SEGMENT_SCALE[segment] * 400)),
                        "status": AccountStatus.ACTIVE,
                        "opened_on": since,
                    }
                )

            debit_id = f"CARD-{i:06d}-D"
            self.cards.append(self._card_row(debit_id, cid, account_ids[0], CardType.DEBIT, segment))
            credit_id: str | None = None
            if self.rng.random() < 0.5:
                credit_id = f"CARD-{i:06d}-C"
                self.cards.append(self._card_row(credit_id, cid, account_ids[0], CardType.CREDIT, segment))

            profile = _Profile(
                customer_id=cid,
                index=i,
                home=home,
                segment=segment,
                scale=_SEGMENT_SCALE[segment] * self.rng.uniform(0.7, 1.3),
                daily_rate=self.rng.uniform(0.6, 2.2),
                device_id=self._device(),
                ip_address=f"10.{(i >> 16) & 255}.{(i >> 8) & 255}.{i & 255}",
                user_agent=self.rng.choice(USER_AGENTS),
                account_id=account_ids[0],
                account_number=f"SYN{i:08d}01",
                debit_card_id=debit_id,
                credit_card_id=credit_id,
            )
            established = datetime.combine(since, datetime.min.time(), tzinfo=self.end.tzinfo)
            for _ in range(self.rng.randint(2, 5)):
                ben = self._add_beneficiary(cid, established, country=home.country)
                profile.beneficiary_ids.append(ben["id"])
            self.profiles.append(profile)

        # About 20% of customers also pay another customer of this bank.
        for p in self.rng.sample(self.profiles, k=len(self.profiles) // 5):
            other = self.rng.choice(self.profiles)
            if other.customer_id == p.customer_id:
                continue
            ben = self._add_beneficiary(
                p.customer_id,
                self.start - timedelta(days=self.rng.randint(30, 400)),
                name=self.customers[other.index - 1]["full_name"],
                account_number=other.account_number,
                country=other.home.country,
                bank="Synthbank",
                internal_account_id=other.account_id,
            )
            if ben["id"] not in p.beneficiary_ids:
                p.beneficiary_ids.append(ben["id"])

    # ------------------------------------------------------------ transactions
    def _txn(
        self,
        p: _Profile,
        when: datetime,
        ttype: TransactionType,
        channel: TransactionChannel,
        amount: Decimal,
        city: City,
        *,
        merchant: Row | None = None,
        beneficiary_id: str | None = None,
        card_id: str | None = None,
        device_id: str | None = None,
        ip_address: str | None = None,
        description: str = "",
        pattern: FraudPattern = FraudPattern.NONE,
    ) -> Row:
        lat, lon = self._jitter(city)
        digital = channel in (TransactionChannel.ONLINE, TransactionChannel.MOBILE)
        row: Row = {
            "id": None,  # assigned after chronological sort
            "customer_id": p.customer_id,
            "account_id": p.account_id,
            "card_id": card_id,
            "merchant_id": merchant["id"] if merchant else None,
            "beneficiary_id": beneficiary_id,
            "transaction_type": ttype,
            "channel": channel,
            "amount": amount,
            "currency": "USD",
            "occurred_at": when,
            "country": city.country,
            "city": city.name,
            "latitude": lat,
            "longitude": lon,
            "device_id": (device_id or p.device_id) if digital else None,
            "ip_address": (ip_address or p.ip_address) if digital else None,
            "description": description,
            "status": TransactionStatus.COMPLETED,
            "risk_score": None,
            "risk_category": None,
            "is_fraud_label": pattern != FraudPattern.NONE,
            "fraud_pattern": pattern,
            "_seq": len(self._txns),
        }
        self._txns.append(row)
        return row

    def _login(
        self,
        p: _Profile,
        when: datetime,
        outcome: LoginOutcome = LoginOutcome.SUCCESS,
        *,
        device_id: str | None = None,
        ip_address: str | None = None,
        city: City | None = None,
        user_agent: str | None = None,
    ) -> None:
        city = city or p.home
        self.login_events.append(
            {
                "id": self._uuid(),
                "customer_id": p.customer_id,
                "occurred_at": when,
                "outcome": outcome,
                "device_id": device_id or p.device_id,
                "ip_address": ip_address or p.ip_address,
                "country": city.country,
                "city": city.name,
                "user_agent": user_agent or p.user_agent,
            }
        )

    def _category(self, merchant: Row) -> Any:
        return next(c for c in MERCHANT_CATEGORIES if c.mcc == merchant["mcc"])

    def _normal_activity(self, p: _Profile, travel: tuple[datetime, datetime, City] | None) -> None:
        types = [
            TransactionType.CARD_PURCHASE,
            TransactionType.ONLINE_PURCHASE,
            TransactionType.BILL_PAYMENT,
            TransactionType.TRANSFER,
            TransactionType.WITHDRAWAL,
        ]
        weights = [0.5, 0.2, 0.1, 0.1, 0.1]
        home_low_risk = self._merchants_by(high_risk=False, country=p.home.country)
        local_everyday = [
            m for m in home_low_risk if m["city"] == p.home.name and m["mcc"] in _EVERYDAY_MCCS
        ] or home_low_risk

        for day_offset in range(self.cfg.days):
            day = self.start + timedelta(days=day_offset)
            traveling = travel is not None and travel[0] <= day < travel[1]
            city = travel[2] if (traveling and travel) else p.home
            logged_in = False

            if day.day == 1:  # monthly salary keeps balances and history realistic
                self._txn(p, self._time_on(day, 6, 9), TransactionType.DEPOSIT, TransactionChannel.ONLINE,
                          _money(p.scale * self.rng.uniform(35, 45)), p.home, description="Salary credit")

            for _ in range(self._poisson(p.daily_rate)):
                ttype = self.rng.choices(types, weights)[0]
                when = self._time_on(day)
                if ttype == TransactionType.CARD_PURCHASE:
                    pool = (
                        [m for m in self._merchants_by(high_risk=False, country=city.country)
                         if m["city"] == city.name]
                        if traveling else local_everyday
                    ) or local_everyday
                    merchant = self.rng.choice(pool)
                    cat = self._category(merchant)
                    amount = self.rng.uniform(cat.min_amount, min(cat.max_amount, cat.min_amount + p.scale * 2))
                    card = p.credit_card_id if p.credit_card_id and self.rng.random() < 0.4 else p.debit_card_id
                    self._txn(p, when, ttype, TransactionChannel.POS, _money(amount), city,
                              merchant=merchant, card_id=card)
                elif ttype == TransactionType.ONLINE_PURCHASE:
                    merchant = self.rng.choice(home_low_risk)
                    self._txn(p, when, ttype, TransactionChannel.ONLINE,
                              _money(self.rng.lognormvariate(math.log(p.scale), 0.5)), p.home,
                              merchant=merchant, card_id=p.credit_card_id or p.debit_card_id)
                elif ttype == TransactionType.BILL_PAYMENT:
                    self._txn(p, when, ttype, TransactionChannel.ONLINE,
                              _money(self.rng.uniform(30, 250)), p.home, description="Utility bill")
                elif ttype == TransactionType.TRANSFER:
                    if not logged_in:
                        self._login(p, when - timedelta(minutes=self.rng.randint(1, 20)))
                        logged_in = True
                    self._txn(p, when, ttype, TransactionChannel.MOBILE,
                              _money(self.rng.lognormvariate(math.log(p.scale * 3), 0.6)), p.home,
                              beneficiary_id=self.rng.choice(p.beneficiary_ids), description="Transfer")
                else:
                    self._txn(p, when, ttype, TransactionChannel.ATM,
                              _money(self.rng.choice([20, 40, 60, 100, 200]) * (1 + p.scale / 200)), city)

            # Background logins, with an occasional benign failed attempt (typo).
            if not logged_in and self.rng.random() < 0.4:
                when = self._time_on(day)
                if self.rng.random() < 0.03:
                    self._login(p, when - timedelta(seconds=40), LoginOutcome.FAILED)
                self._login(p, when)

    # ------------------------------------------------------- fraud scenarios
    def _fraud_day(self) -> datetime:
        return self.fraud_start + timedelta(days=self.rng.randint(0, self.cfg.fraud_window_days - 1))

    def _account_takeover(self, p: _Profile) -> None:
        city = self.rng.choice(_RISKY_CITIES)
        device, ip = self._device(), f"203.0.113.{self.rng.randint(1, 254)}"
        agent = self.rng.choice(SUSPICIOUS_USER_AGENTS)
        t = self._time_on(self._fraud_day(), 0, 5)
        for k in range(self.rng.randint(3, 6)):
            self._login(p, t + timedelta(seconds=20 * k), LoginOutcome.FAILED,
                        device_id=device, ip_address=ip, city=city, user_agent=agent)
        t += timedelta(minutes=3)
        self._login(p, t, device_id=device, ip_address=ip, city=city, user_agent=agent)
        ben = self._add_beneficiary(p.customer_id, t + timedelta(minutes=2),
                                    country=city.country, bank="Offshore Trust Bank")
        for k in range(self.rng.randint(1, 3)):
            self._txn(p, t + timedelta(minutes=5 + 7 * k), TransactionType.TRANSFER, TransactionChannel.ONLINE,
                      _money(p.scale * self.rng.uniform(15, 30)), city, beneficiary_id=ben["id"],
                      device_id=device, ip_address=ip, description="Transfer",
                      pattern=FraudPattern.ACCOUNT_TAKEOVER)

    def _unusual_transfer(self, p: _Profile) -> None:
        when = self._time_on(self._fraud_day(), 1, 4)
        self._login(p, when - timedelta(minutes=4))
        self._txn(p, when, TransactionType.TRANSFER, TransactionChannel.MOBILE,
                  _money(p.scale * 3 * self.rng.uniform(10, 20)), p.home,
                  beneficiary_id=self.rng.choice(p.beneficiary_ids), description="Transfer",
                  pattern=FraudPattern.UNUSUAL_TRANSFER)

    def _rapid_repeated(self, p: _Profile) -> None:
        t = self._time_on(self._fraud_day())
        merchant = self.rng.choice(self._merchants_by(high_risk=False, country=p.home.country))
        card = p.credit_card_id or p.debit_card_id
        for _ in range(self.rng.randint(6, 12)):
            t += timedelta(seconds=self.rng.randint(30, 150))
            self._txn(p, t, TransactionType.ONLINE_PURCHASE, TransactionChannel.ONLINE,
                      _money(self.rng.uniform(40, 250)), p.home, merchant=merchant, card_id=card,
                      device_id=self._device(), pattern=FraudPattern.RAPID_REPEATED)

    def _new_beneficiary(self, p: _Profile) -> None:
        # Social-engineering scam: genuine customer device, brand-new foreign payee, large transfer.
        t = self._time_on(self._fraud_day())
        self._login(p, t)
        city = self.rng.choice(_RISKY_CITIES)
        ben = self._add_beneficiary(p.customer_id, t + timedelta(minutes=3), country=city.country)
        self._txn(p, t + timedelta(minutes=self.rng.randint(10, 50)), TransactionType.TRANSFER,
                  TransactionChannel.MOBILE, _money(p.scale * 3 * self.rng.uniform(5, 12)), p.home,
                  beneficiary_id=ben["id"], description="Transfer", pattern=FraudPattern.NEW_BENEFICIARY)

    def _unusual_card_purchase(self, p: _Profile) -> None:
        merchant = self.rng.choice(self._merchants_by(high_risk=True))
        cat = self._category(merchant)
        city = next(c for c in HOME_CITIES + FOREIGN_CITIES if c.name == merchant["city"])
        self._txn(p, self._time_on(self._fraud_day(), 0, 6), TransactionType.CARD_PURCHASE,
                  TransactionChannel.ONLINE, _money(self.rng.uniform(cat.max_amount * 0.5, cat.max_amount)), city,
                  merchant=merchant, card_id=p.credit_card_id or p.debit_card_id, device_id=self._device(),
                  ip_address=f"198.51.100.{self.rng.randint(1, 254)}", pattern=FraudPattern.UNUSUAL_CARD_PURCHASE)

    def _unusual_location(self, p: _Profile) -> None:
        # "Impossible travel": genuine home purchase, then a cloned card used abroad minutes later.
        t = self._time_on(self._fraud_day(), 9, 18)
        home_pool = [m for m in self._merchants_by(high_risk=False, country=p.home.country)
                     if m["city"] == p.home.name]
        self._txn(p, t, TransactionType.CARD_PURCHASE, TransactionChannel.POS, _money(self.rng.uniform(15, 80)),
                  p.home, merchant=self.rng.choice(home_pool), card_id=p.debit_card_id)
        city = self.rng.choice(_RISKY_CITIES)
        foreign_pool = [m for m in self.merchants if m["city"] == city.name]
        t += timedelta(minutes=self.rng.randint(30, 90))
        for _ in range(self.rng.randint(2, 4)):
            t += timedelta(minutes=self.rng.randint(5, 25))
            self._txn(p, t, TransactionType.CARD_PURCHASE, TransactionChannel.POS,
                      _money(self.rng.uniform(150, 900)), city, merchant=self.rng.choice(foreign_pool),
                      card_id=p.debit_card_id, pattern=FraudPattern.UNUSUAL_LOCATION)
        self._txn(p, t + timedelta(minutes=10), TransactionType.WITHDRAWAL, TransactionChannel.ATM,
                  _money(self.rng.choice([300, 400, 500])), city, card_id=p.debit_card_id,
                  pattern=FraudPattern.UNUSUAL_LOCATION)

    def _money_mule_ring(self, mules: list[_Profile], victims: list[_Profile]) -> None:
        """Victims pay mule accounts at this bank; mules forward funds to one shared collector."""
        shared_device = self._device()
        shared_ip = f"192.0.2.{self.rng.randint(1, 254)}"
        collector_city = self.rng.choice(_RISKY_CITIES)
        collector_account = f"EXT{self.rng.randint(10**11, 10**12 - 1)}"
        collector_name = f"{self.rng.choice(MERCHANT_NAME_PARTS)} Trading Ltd"
        for mule in mules:
            self.customers[mule.index - 1]["is_synthetic_mule"] = True

        for victim in victims:
            mule = self.rng.choice(mules)
            t = self._time_on(self._fraud_day(), 8, 16)
            self._login(victim, t)
            ben = self._add_beneficiary(
                victim.customer_id, t + timedelta(minutes=2),
                name=self.customers[mule.index - 1]["full_name"], account_number=mule.account_number,
                country=mule.home.country, bank="Synthbank", internal_account_id=mule.account_id,
            )
            amount = _money(self.rng.uniform(1500, 6000))
            self._txn(victim, t + timedelta(minutes=8), TransactionType.TRANSFER, TransactionChannel.MOBILE, amount,
                      victim.home, beneficiary_id=ben["id"], description="Invoice payment",
                      pattern=FraudPattern.MONEY_MULE)
            # Funds land in the mule account...
            arrive = t + timedelta(minutes=10)
            self._txn(mule, arrive, TransactionType.DEPOSIT, TransactionChannel.ONLINE, amount, mule.home,
                      device_id=shared_device, ip_address=shared_ip, description=f"Incoming transfer {victim.account_id}",
                      pattern=FraudPattern.MONEY_MULE)
            # ...and are moved on quickly to the shared collector, keeping a small "commission".
            collector = self._add_beneficiary(
                mule.customer_id, arrive - timedelta(days=self.rng.randint(1, 5)), name=collector_name,
                account_number=collector_account, country=collector_city.country, bank="Offshore Trust Bank",
            )
            out = t + timedelta(minutes=self.rng.randint(30, 180))
            self._login(mule, out - timedelta(minutes=2), device_id=shared_device, ip_address=shared_ip)
            self._txn(mule, out, TransactionType.TRANSFER, TransactionChannel.ONLINE,
                      _money(float(amount) * self.rng.uniform(0.85, 0.95)), mule.home,
                      beneficiary_id=collector["id"], device_id=shared_device, ip_address=shared_ip,
                      description="Transfer", pattern=FraudPattern.MONEY_MULE)

    # ----------------------------------------------------------------- driver
    def generate(self) -> GeneratedDataset:
        self._build_merchants()
        self._build_customers()

        # Assign disjoint customer groups to scenarios.
        f = self.cfg.fraud
        pool = self.rng.sample(self.profiles, k=len(self.profiles))

        def take(n: int) -> list[_Profile]:
            group = pool[:n]
            del pool[:n]
            return group

        scenarios = [
            (take(f.account_takeover), self._account_takeover),
            (take(f.unusual_transfer), self._unusual_transfer),
            (take(f.rapid_repeated), self._rapid_repeated),
            (take(f.new_beneficiary), self._new_beneficiary),
            (take(f.unusual_card_purchase), self._unusual_card_purchase),
            (take(f.unusual_location), self._unusual_location),
        ]
        rings = [(take(f.mules_per_ring), take(f.victims_per_ring)) for _ in range(f.money_mule_rings)]

        # Benign travel for ~8% of the remaining customers (realistic false-positive material).
        travellers = {p.customer_id for p in pool[: max(1, len(pool) * 8 // 100)]}

        for p in self.profiles:
            travel = None
            if p.customer_id in travellers:
                begin = self.start + timedelta(days=self.rng.randint(5, self.cfg.days - 10))
                travel = (begin, begin + timedelta(days=self.rng.randint(3, 7)), self.rng.choice(_TRAVEL_CITIES))
            self._normal_activity(p, travel)

        for group, scenario in scenarios:
            for p in group:
                scenario(p)
        for mules, victims in rings:
            self._money_mule_ring(mules, victims)

        self._txns.sort(key=lambda r: (r["occurred_at"], r["_seq"]))
        for n, row in enumerate(self._txns, start=1):
            row["id"] = f"TXN-{n:08d}"
            del row["_seq"]
        self.login_events.sort(key=lambda r: r["occurred_at"])

        return GeneratedDataset(
            config=self.cfg,
            customers=self.customers,
            accounts=self.accounts,
            cards=self.cards,
            merchants=self.merchants,
            beneficiaries=self.beneficiaries,
            transactions=self._txns,
            login_events=self.login_events,
        )
