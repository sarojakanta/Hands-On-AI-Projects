"""Reproducible synthetic banking dataset (no real customer data)."""

from services.synthetic_data.config import GeneratorConfig
from services.synthetic_data.generator import GeneratedDataset, SyntheticDataGenerator

__all__ = ["GeneratedDataset", "GeneratorConfig", "SyntheticDataGenerator"]
