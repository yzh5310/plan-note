import os
import webbrowser


def open_link(link):
    if link.startswith(('https://', 'http://')):
        webbrowser.open(link)
    elif link.startswith('codex://threads/'):
        os.startfile(link)
