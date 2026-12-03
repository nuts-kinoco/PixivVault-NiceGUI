from pathlib import Path


def test_viewer_image_request_has_high_browser_priority():
    script = (Path(__file__).parents[1] / 'src/pixivvault_nicegui/ui/verified_image.js').read_text(encoding='utf8')
    image = script.split('<img ', 1)[1].split('/>', 1)[0]
    assert 'v-for="frame in renderedFrames"' in image
    assert "auto_reveal && frame.id !== preloadFrame?.id ? 'high' : 'auto'" in image
