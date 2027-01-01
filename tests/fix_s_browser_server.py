"""Isolated headless fixture server; no image routes, profile, or remote transport."""
import sys
from nicegui import ui
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.theme import CSS

services = ApplicationServices(1)
services.library = LibrarySnapshot((LibraryWork(Artwork('demo-0001', 'Work', 'Author', author_id='91'), '91'),))

@ui.page('/')
def index():
    ui.add_head_html('<style>' + CSS + '</style>')
    with ui.column().classes('pv-content').style('height:90vh'):
        LibraryView(services, navigation_view='downloaded')

ui.run(host='127.0.0.1', port=int(sys.argv[1]), show=False, reload=False, storage_secret=None)
