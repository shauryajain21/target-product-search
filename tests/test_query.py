import pytest

from tps.query import apply_overrides, parse


@pytest.mark.parametrize(
    ("query", "expected_filter", "expected_sort"),
    [
        ("lamp under $50", {"max_price": 50.0}, None),
        ("lamp below 50 dollars", {"max_price": 50.0}, None),
        ("lamp below 50 dollar", {"max_price": 50.0}, None),
        ("lamp below 50 usd", {"max_price": 50.0}, None),
        ("lamp below 50 bucks", {"max_price": 50.0}, None),
        ("lamp less than $30", {"max_price": 30.0}, None),
        ("lamp $20-$40", {"min_price": 20.0, "max_price": 40.0}, None),
        ("lamp between 20 and 40 dollars", {"min_price": 20.0, "max_price": 40.0}, None),
        ("lamp over $100", {"min_price": 100.0}, None),
        ("lamp at least $10", {"min_price": 10.0}, None),
        ("toddler shoes 1-2 years", {}, None),
        ("dumbbells under 5 lbs", {}, None),
        ("dumbbells under 5lbs", {}, None),
        ("tv over 50 inch", {}, None),
        ("3-4 person tent", {}, None),
        ("headphones under 50", {"max_price": 50.0}, None),
        ("$20-$40 lamp", {"min_price": 20.0, "max_price": 40.0}, None),
        ("rug between 100 and 200 dollars", {"min_price": 100.0, "max_price": 200.0}, None),
        ("lamp 4+ stars", {"min_rating": 4.0}, None),
        ("lamp at least 4 stars", {"min_rating": 4.0}, None),
        ("lamp 4 stars and up", {"min_rating": 4.0}, None),
        ("highly rated lamp", {"min_rating": 4.0}, None),
        ("lamp on sale", {"on_sale": True}, None),
        ("lamp in stock", {"in_stock": True}, None),
        ("cheapest lamp", {}, "price_asc"),
        ("best rated lamp", {}, "rating_desc"),
        ("top rated lamp", {}, "rating_desc"),
    ],
)
def test_query_parse_patterns(query, expected_filter, expected_sort):
    _, filters, sort, _ = parse(query, [])
    assert filters == expected_filter
    assert sort == expected_sort


def test_brand_matching_prefers_longest_whole_word_without_removing_query():
    query = "Sony Pictures Home Entertainment film"
    clean, filters, _, brand_boost = parse(query, ["Sony", "Sony Pictures"])
    assert brand_boost == "Sony Pictures"
    assert "brand" not in filters
    assert clean == query
    clean, filters, _, brand_boost = parse("Sony", ["Sony"])
    assert brand_boost is None
    assert clean == "Sony"
    clean, filters, _, brand_boost = parse("Sony Pictures", ["Sony", "Sony Pictures"])
    assert brand_boost is None
    assert clean == "Sony Pictures"


def test_explicit_filters_override_parsed_filters():
    _, filters, _, _ = parse("lamp under $50 on sale", [])
    assert apply_overrides(filters, {"max_price": 20, "on_sale": False}) == {
        "max_price": 20,
        "on_sale": False,
    }
    _, filters, _, brand_boost = parse("Sony Pictures headphones", ["Sony Pictures"])
    assert brand_boost == "Sony Pictures"
    assert apply_overrides(filters, {"brand": "Other"})["brand"] == "Other"
