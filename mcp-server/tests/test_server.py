import asyncio
import base64
import json
from typing import get_args

import pytest
from mcp import Client, MCPError

import journal
from server import ART_DIR, CARDS, SYMBOLS, WAITE, Facing, Pose, mcp, rng


# Client(mcp) runs the server in-process: the same calls Claude makes, no subprocess.
# ask(lambda client: client.list_tools()) opens a client, makes one call, and returns the result.
def ask(request):
    async def run():
        async with Client(mcp) as client:
            return await request(client)
    return asyncio.run(run())


def call(tool, arguments):
    return ask(lambda client: client.call_tool(tool, arguments))


def call_json(tool, arguments):
    return json.loads(call(tool, arguments).content[0].text)


# The menu Claude reads lists get_card with its description and an id input.
def test_menu_lists_get_card():
    tools = {tool.name: tool for tool in ask(lambda client: client.list_tools()).tools}

    assert 'get_card' in tools
    assert tools['get_card'].description.startswith('Look up one tarot card by id')
    assert tools['get_card'].input_schema['required'] == ['id']


# A known id returns that card's data, once, as text.
def test_get_card_returns_the_card():
    result = call('get_card', {'id': 'moon'})

    assert not result.is_error
    assert len(result.content) == 1
    assert result.structured_content is None
    assert json.loads(result.content[0].text)['name'] == 'The Moon'


# An unknown id is an error Claude can recover from: it lists the valid ids.
def test_get_card_unknown_id_lists_valid_ids():
    result = call('get_card', {'id': 'the-moon'})

    assert result.is_error
    assert "No card with id 'the-moon'" in result.content[0].text
    assert 'moon' in result.content[0].text


# show_card returns two blocks: a line of text, then the card's art as an image Claude can look at.
def test_show_card_returns_text_then_the_picture():
    result = call('show_card', {'id': 'two-of-cups'})

    assert not result.is_error
    text, image = result.content
    assert text.text.startswith('Two of Cups. Details in the picture: ')
    assert image.type == 'image'
    assert image.mime_type == 'image/webp'
    assert base64.b64decode(image.data)[8:12] == b'WEBP'


# Every card has its art, so show_card never fails on a real id.
def test_every_card_has_art():
    assert [c['id'] for c in CARDS if not (ART_DIR / f"{c['id']}.webp").exists()] == []


def test_show_card_unknown_id_lists_valid_ids():
    result = call('show_card', {'id': 'the-moon'})

    assert result.is_error
    assert "No card with id 'the-moon'" in result.content[0].text


# Every card where Waite says "cloud", in the picture or a meaning, with only those sentences.
def test_search_waite_finds_every_cloud():
    found = call_json('search_waite', {'word': 'Cloud'})['matches']

    assert {(m['card_id'], m['part']) for m in found} == {
        ('judgement', 'picture'), ('ace-of-wands', 'picture'), ('ace-of-wands', 'reversed'),
        ('ace-of-cups', 'picture'), ('four-of-cups', 'picture'), ('ace-of-swords', 'picture'),
        ('three-of-swords', 'picture'), ('page-of-swords', 'picture'), ('ace-of-pentacles', 'picture'),
    }
    three_of_swords = next(m for m in found if m['card_id'] == 'three-of-swords')
    assert three_of_swords['card'] == 'Three of Swords'
    assert three_of_swords['sentences'] == ['Three swords piercing a heart; cloud and rain behind.']


def test_search_waite_no_match_is_an_empty_list():
    assert call_json('search_waite', {'word': 'bicycle'})['matches'] == []


# Symbol ids are typed by hand, so a typo would silently drop a card from find_cards.
def test_symbol_ids_line_up():
    symbol_ids = {s['id'] for s in SYMBOLS}
    used = set()
    for card in CARDS:
        assert set(card['symbols']) <= symbol_ids, card['id']
        for detail in card['details']:
            assert set(detail['symbols']) <= set(card['symbols']), (card['id'], detail['id'])
        used |= set(card['symbols'])

    assert used == symbol_ids
    assert all(s['across'] for s in SYMBOLS)


def test_full_deck_with_every_field():
    fields = {'summary', 'meaning', 'advice', 'affirmation', 'as_a_person', 'facing', 'pose'}
    assert len(CARDS) == 78
    for card in CARDS:
        assert fields <= card.keys(), card['id']
        assert card['facing'] in {None, *get_args(Facing)}, card['id']
        assert card['pose'] in {None, *get_args(Pose)}, card['id']


def test_every_card_has_waite_text():
    assert {c['id'] for c in CARDS} == {c['id'] for c in WAITE['cards']}


# The question the data shape was for: other cards with pillars, and what pillars mean.
def test_find_cards_by_symbol():
    found = call_json('find_cards', {'symbol': 'pillars'})

    assert [c['id'] for c in found['cards']] == ['high-priestess', 'hierophant', 'justice', 'death']
    assert found['symbol']['name'] == 'Pillars'


# Filters combine: crowns are on many cards, but only three Swords.
def test_find_cards_filters_combine():
    found = call_json('find_cards', {'symbol': 'crown', 'suit': 'swords'})

    assert [c['id'] for c in found['cards']] == ['ace-of-swords', 'queen-of-swords', 'king-of-swords']


def test_find_cards_by_rank():
    found = call_json('find_cards', {'rank': 7})

    assert [c['id'] for c in found['cards']] == ['seven-of-wands', 'seven-of-cups', 'seven-of-swords', 'seven-of-pentacles']


# Pose and facing come from the art: who is falling, and whose back is turned, in one suit.
def test_find_cards_by_pose_and_facing():
    falling = call_json('find_cards', {'pose': 'falling'})
    away_cups = call_json('find_cards', {'facing': 'away', 'suit': 'cups'})

    assert [c['id'] for c in falling['cards']] == ['tower']
    assert [c['id'] for c in away_cups['cards']] == ['seven-of-cups', 'eight-of-cups', 'ten-of-cups']


# Bad input is an error Claude can read: an unknown symbol lists the valid ones, a bad suit fails the schema.
def test_find_cards_bad_input():
    assert call('find_cards', {}).is_error
    unknown = call('find_cards', {'symbol': 'pilars'})
    assert unknown.is_error and 'pillars' in unknown.content[0].text
    assert call('find_cards', {'suit': 'hearts'}).is_error


# Every spread is listed with its positions, so Claude can pick one by id.
def test_list_spreads():
    spreads = call_json('list_spreads', {})

    assert [s['id'] for s in spreads][:2] == ['single', 'past-present-future']
    assert spreads[1]['positions'] == ['Past', 'Present', 'Future']


# A draw has one card per position, in order, with no card drawn twice. Random, so check what is always true.
def test_draw_cards_fills_each_position_once():
    draws = call_json('draw_cards', {'spread_id': 'celtic-cross'})

    assert len(draws) == 10
    assert draws[0]['position'] == 'The heart of the matter'
    assert len({d['card_id'] for d in draws}) == 10


# Pinning the random number forces a reversal, so the reversed keywords can be checked.
def test_draw_cards_reversed_uses_reversed_keywords(monkeypatch):
    monkeypatch.setattr(rng, 'random', lambda: 0.0)

    draw = call_json('draw_cards', {'spread_id': 'single'})[0]
    card = next(c for c in CARDS if c['id'] == draw['card_id'])

    assert draw['reversed']
    assert draw['keywords'] == card['keywords']['reversed']


# An unknown spread is an error that lists the valid ids.
def test_draw_cards_unknown_spread_lists_valid_ids():
    result = call('draw_cards', {'spread_id': 'three-card'})

    assert result.is_error
    assert 'past-present-future' in result.content[0].text


def read_waite(card_id):
    return ask(lambda client: client.read_resource(f'tarot://waite/{card_id}')).contents[0].text


# A resource with {id} in it is listed as a template, not as one resource per card.
def test_waite_is_a_resource_template():
    templates = ask(lambda client: client.list_resource_templates()).resource_templates

    assert 'tarot://waite/{id}' in [t.uri_template for t in templates]


# Reading a card returns Waite's own words and the credit line.
def test_waite_moon():
    text = read_waite('moon')

    assert 'The path between the towers is the issue into the unknown.' in text
    assert 'Upright: Hidden enemies, danger' in text
    assert 'Source: Arthur Edward Waite' in text


# Waite gives the Two of Cups no reversed meaning, so the resource leaves that line out.
def test_waite_two_of_cups_has_no_reversed_line():
    text = read_waite('two-of-cups')

    assert 'Upright: Love, passion' in text
    assert 'Reversed:' not in text


# An unknown card is a protocol error for the app, not a result Claude reads.
# It's caught inside the async with, because escaping it wraps the error in an ExceptionGroup.
def test_waite_unknown_card_is_a_protocol_error():
    async def run():
        async with Client(mcp) as client:
            with pytest.raises(MCPError, match="No Waite text for 'the-moon'"):
                await client.read_resource('tarot://waite/the-moon')
    asyncio.run(run())


# The prompt is on the prompts menu with an optional question.
def test_daily_draw_is_listed():
    prompts = {p.name: p for p in ask(lambda client: client.list_prompts()).prompts}

    assert prompts['daily_draw'].arguments[0].name == 'question'
    assert not prompts['daily_draw'].arguments[0].required


# The question goes into the message, and Claude is told to hold back the meaning.
def test_daily_draw_includes_question_and_waits():
    result = ask(lambda client: client.get_prompt('daily_draw', {'question': 'What needs my attention?'}))
    text = result.messages[0].content.text

    assert 'What needs my attention?' in text
    assert "Don't share keywords or meanings until I have written my first impression" in text


THREE = [{'card_id': 'moon'}, {'card_id': 'sun', 'reversed': True}, {'card_id': 'star'}]


# Saved through one tool, read back through the other, with names filled in for Claude.
def test_save_then_get_reading(empty_journal):
    saved = call_json('save_reading', {'spread_id': 'past-present-future', 'cards': THREE, 'reflection': 'Foggy, then clearer.'})
    reading = call_json('get_readings', {})[0]

    assert reading['id'] == saved['id']
    assert [c['position_name'] for c in reading['cards']] == ['Past', 'Present', 'Future']
    assert reading['cards'][1]['card'] == 'The Sun'
    assert reading['cards'][1]['reversed']
    assert reading['entries'][0]['body'] == 'Foggy, then clearer.'


# The filtering happens in the tool, so Claude gets only the readings it asked about.
def test_get_readings_filters_combine(empty_journal):
    call('save_reading', {'spread_id': 'past-present-future', 'cards': THREE})
    call('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'moon'}]})
    call('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'tower'}]})

    assert len(call_json('get_readings', {'card_id': 'moon'})) == 2
    assert len(call_json('get_readings', {'card_id': 'moon', 'spread_id': 'single'})) == 1
    assert call_json('get_readings', {'since': '2999-01-01'}) == []


# Edited through Claude, read back the way the app reads it, and flagged to the client as overwriting.
def test_edit_reflection_replaces_the_text(empty_journal):
    saved = call_json('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'moon'}], 'reflection': 'Foggy.'})
    call('edit_reflection', {'reading_id': saved['id'], 'reflection': 'Foggy, then clearer.'})
    tools = {tool.name: tool for tool in ask(lambda client: client.list_tools()).tools}

    assert [e['body'] for e in call_json('get_readings', {})[0]['entries']] == ['Foggy, then clearer.']
    assert tools['edit_reflection'].annotations.destructive_hint


# Someone else's reading is "no such reading", the same as the REST door.
def test_edit_reflection_only_your_own(empty_journal, monkeypatch):
    saved = call_json('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'moon'}]})
    monkeypatch.setattr('server.current_user', lambda: 'someone-else')

    result = call('edit_reflection', {'reading_id': saved['id'], 'reflection': 'Mine now.'})
    assert result.is_error
    assert 'No reading with id' in result.content[0].text


# The server does the set work: what the cards share, and what only each one has.
def test_compare_cards_shared_and_only_here():
    result = call_json('compare_cards', {'ids': ['ace-of-cups', 'ace-of-swords']})

    assert result['shared']['symbols'] == ['Cloud', 'Dew', 'Hand from a cloud']
    assert result['cards'][1]['only_here'] == ['Crown', 'Heights and edges', 'Sword']


def test_compare_cards_bad_input():
    assert "No card with id 'the-moon'" in call('compare_cards', {'ids': ['star', 'the-moon']}).content[0].text
    assert call('compare_cards', {'ids': ['star']}).is_error


# The week's readings travel inside the prompt, with the instructions.
def test_weekly_review_carries_the_readings(empty_journal):
    call('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'moon'}], 'reflection': 'Bertha again.'})
    text = ask(lambda client: client.get_prompt('weekly_review', {'days': '14'})).messages[0].content.text

    assert 'from the last 14 days' in text
    assert 'Bertha again.' in text
    assert 'Call show_card' in text


# Each mistake comes back as an error Claude can fix and retry.
def test_save_reading_bad_input(empty_journal):
    assert "needs 3 cards, not 1" in call('save_reading', {'spread_id': 'past-present-future', 'cards': [{'card_id': 'moon'}]}).content[0].text
    assert "No card with id 'the-moon'" in call('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'the-moon'}]}).content[0].text
    assert "No card with id 'the-moon'" in call('get_readings', {'card_id': 'the-moon'}).content[0].text
    assert call_json('get_readings', {}) == []


def save_moon(reflection=''):
    return call_json('save_reading', {'spread_id': 'single', 'cards': [{'card_id': 'moon'}], 'reflection': reflection})['id']


# dry_run is the approval step: it shows each before and after and saves nothing.
def test_bulk_edit_dry_run_saves_nothing(empty_journal):
    first = save_moon('Foggy.')
    second = save_moon('Bertha again.')
    edits = [
        {'reading_id': first, 'current': 'Foggy.', 'reflection': 'Foggy. #moon'},
        {'reading_id': second, 'current': 'Bertha again.', 'reflection': 'Bertha again.'},
    ]

    preview = call_json('bulk_edit_reflections', {'edits': edits, 'dry_run': True})

    assert preview['saved'] is False
    assert preview['changes'] == [{'reading_id': first, 'before': 'Foggy.', 'after': 'Foggy. #moon'}]
    assert preview['unchanged'] == [second]
    assert sorted(r['entries'][0]['body'] for r in call_json('get_readings', {})) == ['Bertha again.', 'Foggy.']


# Without dry_run every edit is saved, and an edit that changes nothing leaves its updated_at alone.
def test_bulk_edit_saves_and_skips_unchanged(empty_journal):
    first = save_moon('Foggy.')
    second = save_moon('Bertha again.')
    no_reflection = save_moon()

    result = call_json('bulk_edit_reflections', {'edits': [
        {'reading_id': first, 'current': 'Foggy.', 'reflection': 'Foggy. #moon'},
        {'reading_id': second, 'current': 'Bertha again.', 'reflection': 'Bertha again.'},
        {'reading_id': no_reflection, 'current': '', 'reflection': 'Written later.'},
    ]})
    entries = {r['id']: r['entries'][0] for r in call_json('get_readings', {})}

    assert result == {'saved': True, 'changed': [first, no_reflection], 'unchanged': [second]}
    assert entries[first]['body'] == 'Foggy. #moon'
    assert entries[first]['updated_at'] is not None
    assert entries[second]['updated_at'] is None
    assert entries[no_reflection]['body'] == 'Written later.'


# A reflection changed after it was read stops the whole batch: nothing is saved, and the error says which.
def test_bulk_edit_is_all_or_nothing(empty_journal):
    first = save_moon('Foggy.')
    second = save_moon('Bertha again.')
    call('edit_reflection', {'reading_id': second, 'reflection': 'Changed in the app.'})

    result = call('bulk_edit_reflections', {'edits': [
        {'reading_id': first, 'current': 'Foggy.', 'reflection': 'Foggy. #moon'},
        {'reading_id': second, 'current': 'Bertha again.', 'reflection': 'Bertha again. #moon'},
    ]})

    assert result.is_error
    assert 'Nothing was saved' in result.content[0].text
    assert f"{second}: changed since it was read; it now says 'Changed in the app.'" in result.content[0].text
    assert sorted(r['entries'][0]['body'] for r in call_json('get_readings', {})) == ['Changed in the app.', 'Foggy.']


# Someone else's reading, or no such id, is "no such reading" and stops the batch too.
def test_bulk_edit_only_your_own(empty_journal, monkeypatch):
    mine = save_moon('Foggy.')
    monkeypatch.setattr('server.current_user', lambda: 'someone-else')

    result = call('bulk_edit_reflections', {'edits': [
        {'reading_id': mine, 'current': 'Foggy.', 'reflection': 'Mine now.'},
        {'reading_id': 'not-a-uuid', 'current': '', 'reflection': 'Nope.'},
    ]})

    assert result.is_error
    assert f'{mine}: no reading with this id' in result.content[0].text
    assert 'not-a-uuid: no reading with this id' in result.content[0].text


def test_bulk_edit_bad_input(empty_journal):
    reading = save_moon('Foggy.')
    twice = [{'reading_id': reading, 'current': 'Foggy.', 'reflection': 'A'}, {'reading_id': reading, 'current': 'Foggy.', 'reflection': 'B'}]
    tools = {tool.name: tool for tool in ask(lambda client: client.list_tools()).tools}

    assert 'More than once: ' + reading in call('bulk_edit_reflections', {'edits': twice}).content[0].text
    assert call('bulk_edit_reflections', {'edits': []}).is_error
    assert tools['bulk_edit_reflections'].annotations.destructive_hint


# An empty reflection removes it: the reading is left with no entry, the way save_reading leaves one with none.
def test_bulk_edit_empty_removes_the_reflection(empty_journal):
    reading = save_moon('TEST, safe to delete.')

    result = call_json('bulk_edit_reflections', {'edits': [{'reading_id': reading, 'current': 'TEST, safe to delete.', 'reflection': ''}]})

    assert result['changed'] == [reading]
    assert call_json('get_readings', {})[0]['entries'] == []


# dry_run shows the whole readings that would go, so the user approves what they can read, and deletes nothing.
def test_delete_dry_run_deletes_nothing(empty_journal):
    first = save_moon('TEST one.')
    save_moon('Keep me.')

    preview = call_json('delete_readings', {'reading_ids': [first], 'dry_run': True})

    assert preview['deleted'] is False
    assert [r['id'] for r in preview['readings']] == [first]
    assert preview['readings'][0]['cards'][0]['card'] == 'The Moon'
    assert preview['readings'][0]['entries'][0]['body'] == 'TEST one.'
    assert len(call_json('get_readings', {})) == 2


# Without dry_run the readings go, with their cards and entries, and the rest stay.
def test_delete_removes_only_those(empty_journal):
    first = save_moon('TEST one.')
    second = save_moon('TEST two.')
    keep = save_moon('Keep me.')

    result = call_json('delete_readings', {'reading_ids': [first, second]})

    assert result == {'deleted': [first, second]}
    assert [r['id'] for r in call_json('get_readings', {})] == [keep]
    with journal.connect() as conn:
        assert conn.execute('select count(*) as n from entries').fetchone()['n'] == 1
        assert conn.execute('select count(*) as n from reading_cards').fetchone()['n'] == 1


# One id that isn't a reading stops the whole batch: the good id beside it isn't deleted either.
def test_delete_is_all_or_nothing(empty_journal):
    mine = save_moon('TEST one.')

    result = call('delete_readings', {'reading_ids': [mine, 'not-a-uuid']})

    assert result.is_error
    assert 'Nothing was deleted. No reading with these ids in this journal: not-a-uuid' in result.content[0].text
    assert [r['id'] for r in call_json('get_readings', {})] == [mine]


# Someone else's reading is "no such reading", the same as edit_reflection.
def test_delete_only_your_own(empty_journal, monkeypatch):
    mine = save_moon('Keep me.')
    monkeypatch.setattr('server.current_user', lambda: 'someone-else')

    result = call('delete_readings', {'reading_ids': [mine]})

    assert result.is_error
    assert mine in result.content[0].text
    with journal.connect() as conn:
        assert conn.execute('select count(*) as n from readings').fetchone()['n'] == 1


def test_delete_bad_input(empty_journal):
    reading = save_moon()
    tools = {tool.name: tool for tool in ask(lambda client: client.list_tools()).tools}

    assert 'More than once: ' + reading in call('delete_readings', {'reading_ids': [reading, reading]}).content[0].text
    assert call('delete_readings', {'reading_ids': []}).is_error
    assert tools['delete_readings'].annotations.destructive_hint
