"""Fixtures for the SQL verifier tests: small hand-built catalogs, no database."""
import pytest

from catalog.models import Catalog, CatalogColumn, CatalogTable

DIALECTS = ["sqlite", "duckdb", "postgres", "postgresql", "mysql", "unknown", None]


def column(name, **kwargs):
    return CatalogColumn(name=name, **kwargs)


def table(name, columns):
    return CatalogTable(name=name, columns=columns)


def catalog(*tables, db_type="sqlite"):
    return Catalog(tenant_id="t", connection_id="c", db_type=db_type, schema_hash="h",
                   tables={t.name: t for t in tables})


@pytest.fixture
def shop_catalog():
    """Customer / Invoice / Track, with values on the low-cardinality columns."""
    return catalog(
        table("Customer", [
            column("CustomerId", data_type="INTEGER"),
            column("FirstName", data_type="NVARCHAR(40)", is_pii=True,
                   pii_reason="column name suggests person name"),
            column("LastName", data_type="NVARCHAR(20)",
                   enum_values=["Holý", "Smith", "O'Brien", " Padded ", "Mixed"],
                   cardinality="low", distinct_count=5),
            column("Country", data_type="NVARCHAR(40)",
                   enum_values=["Germany", "Brazil", "Canada"], cardinality="low",
                   distinct_count=3),
            column("City", data_type="NVARCHAR(40)",
                   sample_values=["Berlin", "Toronto"], cardinality="high"),
            column("SignupDate", data_type="DATE", enum_values=["2009-01-01"]),
            column("Score", data_type="INTEGER", enum_values=["10", "20"]),
            column("Ambiguous", data_type="TEXT", enum_values=["Resume", "Résumé"]),
        ]),
        table("Invoice", [
            column("InvoiceId", data_type="INTEGER"),
            column("CustomerId", data_type="INTEGER"),
            column("Total", data_type="NUMERIC"),
        ]),
        table("Track", [
            column("TrackId", data_type="INTEGER"),
            column("Name", data_type="NVARCHAR(200)"),
        ]),
    )
