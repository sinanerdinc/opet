import pytest

from opet.errors import DistrictNotFoundError, ProvinceNotFoundError
from opet.lookup import normalize, resolve_district, resolve_provinces
from opet.models import District, Province

PROVINCES = [
    Province(code=6, name="ANKARA"),
    Province(code=32, name="ISPARTA"),
    Province(code=34, name="İSTANBUL ANADOLU"),
    Province(code=35, name="İZMİR"),
    Province(code=934, name="İSTANBUL AVRUPA"),
]


def test_normalize_turkish():
    assert normalize("İSTANBUL ANADOLU") == "istanbul anadolu"
    assert normalize("ISPARTA") == "isparta"
    assert normalize("Kadıköy") == normalize("KADIKÖY") == "kadikoy"


def test_plate_34_returns_both_istanbul_sides():
    assert [p.code for p in resolve_provinces("34", PROVINCES)] == [34, 934]
    assert [p.code for p in resolve_provinces(34, PROVINCES)] == [34, 934]


def test_opet_code_and_names():
    assert [p.code for p in resolve_provinces("934", PROVINCES)] == [934]
    assert [p.code for p in resolve_provinces("06", PROVINCES)] == [6]
    assert [p.code for p in resolve_provinces("avrupa", PROVINCES)] == [934]
    assert [p.code for p in resolve_provinces("izmir", PROVINCES)] == [35]
    assert [p.code for p in resolve_provinces("istanbul", PROVINCES)] == [34, 934]


def test_plate_property():
    assert Province(code=934, name="X").plate == 34


def test_unknown_province():
    with pytest.raises(ProvinceNotFoundError):
        resolve_provinces("99", PROVINCES)


DISTRICTS = [
    District(code="034009", name="KADIKÖY", province_code=34, province_name="İSTANBUL ANADOLU"),
    District(code="034002", name="ANADOLU_Y_MERKEZ", province_code=34, province_name="X"),
    District(code="934012", name="BAKIRKÖY", province_code=934, province_name="X"),
    District(code="934001", name="BAHÇELİEVLER", province_code=934, province_name="X"),
]


def test_resolve_district():
    assert resolve_district("kadikoy", DISTRICTS).code == "034009"
    assert resolve_district("934012", DISTRICTS).name == "BAKIRKÖY"
    assert resolve_district("bahçeli", DISTRICTS).code == "934001"


def test_ambiguous_district():
    with pytest.raises(DistrictNotFoundError, match="ambiguous"):
        resolve_district("köy", DISTRICTS)
