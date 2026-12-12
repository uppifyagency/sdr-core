from sdr_core.bench.rules import signature, violations


def test_same_moves_across_languages():
    first = (
        "Hi Lee,\nI read your post. I work at the studio. Imagine a quiet room.\n"
        "https://studio.example/work\nIs it open?\nPS: I won't write again.\nBest,\nAlex"
    )
    second = (
        "Buongiorno, ho visto la sala. Mi chiamo Ada. Già me la immagino.\n"
        "Un nostro progetto. Avete foto?\nPS: Basta dirmelo.\nUn saluto,\nAda"
    )
    assert (
        signature(first)
        == signature(second)
        == ("hook", "intro", "scene", "proof", "question", "exit")
    )


def test_order_and_repetition_matter():
    scene = "I can picture the terrace."
    question = "Which room?"
    assert signature(f"{scene} {question}") != signature(f"{question} {scene}")
    assert signature(f"{question} {question}") == ("question", "question")
    assert signature("") == ()


def test_rules_count_once_per_email():
    assert (
        violations("quiet rooms", "One detail at https://studio.example/?page=1. Any news?") == []
    )
    assert violations(
        "Re: free offer!", "Only €50! 100 USD! https://a.example https://b.example"
    ) == [
        "reply_prefix",
        "sales_subject",
        "exclamation",
        "multiple_links",
        "price",
        "question_count",
    ]
    assert violations("hello", "When?") == ["subject_length"]
