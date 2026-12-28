from app.game import logic


def test_card_and_lines():
    card = logic.new_card()
    assert card[2][2] == logic.FREE
    assert not logic.has_line(card, set())
    assert logic.has_line(card, set(card[0]))
    assert logic.has_line(card, {card[i][i] for i in range(5)})


def test_draw_order_is_repeatable():
    assert logic.draw_order("x") == logic.draw_order("x")
    assert sorted(logic.draw_order("x")) == list(range(1, 76))
