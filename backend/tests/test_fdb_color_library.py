from app.services.fdb_color_library import colors_diff, fdb_color_entries, hex_key, real_name


def test_hex_key_treats_opaque_alpha_as_equal():
    assert hex_key("#ff0000ff") == hex_key("#FF0000") == "#FF0000"
    assert hex_key("#ff000080") == "#FF000080"


def test_real_name_rejects_hex_and_truncates():
    assert real_name("#abc") is None and real_name("  ") is None and real_name(None) is None
    assert real_name(" Rot ") == "Rot"
    assert len(real_name("x" * 150)) == 100


def test_entries_fall_back_to_color_name_only_for_single_color():
    single = fdb_color_entries({"colors": [{"hex_code": "#fff"}], "color_name": "Weiss"})
    assert single[0]["name"] == "Weiss"
    multi = fdb_color_entries({"colors": [{"hex_code": "#fff"}, {"hex_code": "#000"}], "color_name": "Mix"})
    assert [e["name"] for e in multi] == [None, None]


def test_colors_diff_rules():
    fil = {"colors": [{"hex_code": "#FF0000", "color_name": "Feuerrot", "position": 1}]}
    assert colors_diff(fil, [("#FF0000", "feuerrot ")]) is None  # Gross/Klein, Raender
    assert colors_diff(fil, [("#FF0000", "Rot")])["new"] == [{"hex_code": "#ff0000", "name": "Feuerrot"}]
    assert colors_diff(fil, [("#FF0000", "Rot"), ("#00FF00", "Gruen")]) is not None  # Laenge
    assert colors_diff({"colors": []}, [("#FF0000", "Rot")]) is None  # FDB ohne Farben
    nameless = {"colors": [{"hex_code": "#FF0000"}]}
    assert colors_diff(nameless, [("#FF0000", "Egal")]) is None
