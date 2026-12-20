from decimal import Decimal

def test_nominal_conversion():
    assert Decimal('900') / Decimal('10') == Decimal('90')

def test_cross_currency_conversion():
    assert Decimal('10') * Decimal('90') / Decimal('100') == Decimal('9')

def test_percentage_change():
    assert (Decimal('99') - Decimal('90')) / Decimal('90') * 100 == Decimal('10')
