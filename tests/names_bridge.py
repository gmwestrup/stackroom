import os, sys
R = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docker", "app")
sys.path[:0] = [R, os.path.join(R, "engine")]


def clean(t, a):
    from names import clean_title
    return clean_title(t, a.replace("|", ","))[0].get("title", t)
