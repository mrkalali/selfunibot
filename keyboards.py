def keyboard(items=(), back="home", *, home=True, columns=1):
    buttons = [{"text": str(text), "callback_data": str(data)} for text, data in items]
    rows = [buttons[i:i+columns] for i in range(0, len(buttons), columns)]
    if back and back != "home":
        rows.append([{"text": "بازگشت", "callback_data": back}])
    if home:
        rows.append([{"text": "خانه", "callback_data": "home"}])
    if any(
        not 1 <= len(b["callback_data"].encode()) <= 64 for row in rows for b in row
    ):
        raise ValueError("Callback exceeds Bale limit")
    return {"inline_keyboard": rows}
