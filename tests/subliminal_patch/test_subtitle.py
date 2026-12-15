from subliminal_patch import subtitle


def test_guess_matches_w_edition_only_video(movies):
    movie = movies["dune"]
    movie.edition = "Director's Cut"
    matches = subtitle.guess_matches(movie, {})
    assert "edition" not in matches


def test_guess_matches_w_edition_only_guess(movies):
    movie = movies["dune"]
    movie.edition = None
    matches = subtitle.guess_matches(movie, {"edition": "Director's Cut"})
    assert "edition" not in matches


def test_guess_matches_w_edition_both(movies):
    movie = movies["dune"]
    movie.edition = "Director's Cut"
    matches = subtitle.guess_matches(movie, {"edition": "Director's Cut"})
    assert "edition" in matches


def test_guess_matches_w_edition_both_empty(movies):
    movie = movies["dune"]
    movie.edition = None
    matches = subtitle.guess_matches(movie, {})
    assert "edition" in matches


def test_korean_cp949_subtitle_decoding():
    from subzero.language import Language

    # Contains Hangul syllables in CP949 (UHC) outside EUC-KR and invalid in UTF-8
    korean_text = "1\n00:00:01,000 --> 00:00:02,000\n안녕하세요 뷁 똠방각하\n"
    sub = subtitle.Subtitle(Language("kor"))
    sub.content = korean_text.encode("cp949")

    assert sub.guess_encoding() == "cp949"
    assert sub.text == korean_text


def test_korean_euc_kr_subtitle_decoding():
    from subzero.language import Language

    korean_text = "1\n00:00:01,000 --> 00:00:02,000\n안녕하세요 한국어 자막입니다\n"
    sub = subtitle.Subtitle(Language("kor"))
    sub.content = korean_text.encode("euc_kr")

    assert sub.guess_encoding() in ("cp949", "euc_kr")
    assert sub.text == korean_text


def test_korean_utf8_subtitle_stays_utf8():
    from subzero.language import Language

    korean_text = "1\n00:00:01,000 --> 00:00:02,000\n안녕하세요 한국어 자막입니다\n"
    sub = subtitle.Subtitle(Language("kor"))
    sub.content = korean_text.encode("utf-8")

    assert sub.guess_encoding() == "utf-8"
    assert sub.text == korean_text
