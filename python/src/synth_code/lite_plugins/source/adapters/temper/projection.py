def transitions(events, cursor):
    return [e for e in events if e["seq"] > cursor]
