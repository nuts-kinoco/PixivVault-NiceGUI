"""pixiv renders [[rb:]] with or without spaces around '>'; the export must too."""
import pytest

from pixivvault_nicegui.novel_practical_export import _content


@pytest.mark.parametrize('source', [
    '[[rb:漢字 > かんじ]]',
    '[[rb:漢字>かんじ]]',
    '[[rb: 漢字> かんじ ]]',
])
def test_ruby_is_converted_with_or_without_spaces(source):
    plain, html = _content('前' + source + '後', {})

    assert html == '前<ruby>漢字<rt>かんじ</rt></ruby>後'
    assert plain == '前漢字《かんじ》後'


def test_adjacent_ruby_and_page_break_stay_separate():
    plain, html = _content('[[rb:褒>ほう]][[rb:姒 > じ]][newpage]次', {})

    assert html == '<ruby>褒<rt>ほう</rt></ruby><ruby>姒<rt>じ</rt></ruby><hr/>次'
    assert plain == '褒《ほう》姒《じ》\n\n---\n\n次'


def test_ruby_without_a_reading_separator_is_left_as_written():
    plain, html = _content('[[rb:漢字]]', {})

    assert html == '[[rb:漢字]]'
    assert plain == '[[rb:漢字]]'


def test_broken_markup_does_not_swallow_the_following_ruby():
    plain, html = _content('[[rb:漢字]] と [[rb:a>b]]', {})

    assert html == '[[rb:漢字]] と <ruby>a<rt>b</rt></ruby>'
    assert plain == '[[rb:漢字]] と a《b》'
