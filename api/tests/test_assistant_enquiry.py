from app.schemas.enquiries import EnquiryCreate
from app.services.assistant_enquiry import enquiry_summary, mask_email, mask_phone, plain_text


def _payload(**over: object) -> EnquiryCreate:
    data: dict[str, object] = {
        "type": "standard",
        "packageSlug": "kerala-backwaters-munnar",
        "name": "priya sharma",
        "phone": "9876543210",
        "email": "priya.s@gmail.com",
        "travelMonth": "2027-03-01",
        "adults": 2,
        "children": 1,
        "message": "Prefer a houseboat night",
    }
    data.update(over)
    return EnquiryCreate.model_validate(data)


def test_mask_phone() -> None:
    assert mask_phone("9876543210") == "ending 3210"


def test_mask_email() -> None:
    assert mask_email("priya.s@gmail.com") == "p***@gmail.com"
    assert mask_email("a@x.in") == "***@x.in"


def test_plain_text() -> None:
    assert plain_text("Line1\nline2 \u201chi\u201d \u2026") == 'Line1 line2 "hi" ...'
    assert plain_text("a" * 250) == "a" * 200 + "..."


def test_summary_standard() -> None:
    assert enquiry_summary(_payload(), "Kerala Backwaters & Munnar") == (
        "Enquiry about Kerala Backwaters & Munnar for March 2027, 2 adults, 1 child, "
        'from Priya S., phone ending 3210, email p***@gmail.com. Message: "Prefer a houseboat '
        'night".'
    )


def test_summary_has_no_contact_and_is_ascii_safe() -> None:
    s = enquiry_summary(_payload(message="\u201chi\u201d \u2026"), "Kerala")
    assert "9876543210" not in s and "priya.s@" not in s
    assert all(c not in s for c in "\u20b9\u2022\u201c\u201d\u2018\u2019\u2026")


def test_summary_budget_in_rupees() -> None:
    p = _payload(type="custom", budget=40000, preferredDates="mid March", changes="Add Alleppey")
    s = enquiry_summary(p, "Kerala")
    assert s.startswith("Custom trip enquiry about Kerala")
    assert "Budget: Rs 40,000 per person." in s
    assert 'Preferred dates: "mid March".' in s
    assert 'Changes: "Add Alleppey".' in s


def test_summary_contact_without_package() -> None:
    p = _payload(type="contact", travelMonth=None, children=0, adults=1, message=None)
    assert enquiry_summary(p, None).startswith("General enquiry, 1 adult, from Priya S.")
