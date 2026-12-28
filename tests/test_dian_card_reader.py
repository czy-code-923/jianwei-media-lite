import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from orchestrator import dian_browser as reader


def test_scope_prefers_page_label_over_first_filename():
    title='牧神记 第1季 第01集.mp4 etc 115 files'
    scope='第1季 · 第 1-113 集 / 第 115 集'
    row={'text':f'作者\n{title}\n第1季\n·\n第 1-113 集 /\n第 115 集\n9.15 GB',
         'titles':[title],'unlocked':False,'cost':'8'}
    card=reader.card_value(row)
    assert card['scope']==scope
    assert card['id']==reader.signature(title,scope,int(9.15*1024**3),'作者')
    assert reader.card_scope('第1季\n第 173 集')=='第1季 第 173 集'
    assert reader.card_scope('第1季 · 第1-10 /\n12、15集')=='第1季 · 第1-10 / 12、15集'


def test_season_tooltip_does_not_hide_a_unique_visible_file():
    raw={'text':'作者\n牧神记.S01E115.mp4\n第1季\n1 GB','titles':['第1季'],'unlocked':False}
    assert reader.card_value(raw)['raw_title']=='牧神记.S01E115.mp4'
    assert reader.card_value(raw|{'text':raw['text']+'\n另一集.mp4'})['raw_title']=='第1季'


def test_ordinary_card_preserves_stored_identity_and_supports_binary_units():
    title='仙逆 1-172集 SDR增强版本'
    scope='第1季 · 第 1-172 集'
    row={'text':f'作者\n{title}\n{scope}\n222.5 GB','titles':[title],'unlocked':True}
    card=reader.card_value(row)
    assert card['id']==reader.signature(title,scope,int(222.5*1024**3),'作者')
    assert reader.card_value(row|{'text':'作者\n第1季 · 第173集\n1,234.5 MiB'})['size']==int(1234.5*1024**2)


def test_no_results_is_an_explicit_zero_not_a_positive_total_or_sidebar():
    for title in ('10 条','共 120 条分享','0 条评论','暂无已解锁分享','第1季 · 20 条'):
        assert not reader.explicitly_empty(title)
    for title in ('共 0 条分享','0 条','暂无相关资源','暂无分享'):
        assert reader.explicitly_empty(title)


def test_flat_view_waits_for_loaded_cards_and_does_not_toggle_twice(monkeypatch):
    flat=AsyncMock()
    flat.count.return_value=1
    flat.get_attribute.return_value='true'
    page=MagicMock()
    page.get_by_role.return_value=flat
    result=[{'size':100,'id':'final'}]
    monkeypatch.setattr(reader,'cards',AsyncMock(side_effect=[[],[],[{'size':0}],[{'size':0}],result,result]))
    monkeypatch.setattr(reader.asyncio,'sleep',AsyncMock())
    assert asyncio.run(reader.flat_cards(page))==result
    flat.click.assert_not_called()
    monkeypatch.setattr(reader,'cards',AsyncMock(return_value=[]))
    with pytest.raises(ValueError,match='尚未加载完成'):
        asyncio.run(reader.flat_cards(page))
    flat.get_attribute.return_value='false'
    grouped=[{'size':42,'id':'grouped'}]
    monkeypatch.setattr(reader,'cards',AsyncMock(side_effect=[grouped,grouped,grouped,result,result]))
    assert asyncio.run(reader.flat_cards(page))==result
    flat.click.assert_awaited_once()


def test_resorted_paid_card_never_clicks_replacement():
    button=AsyncMock()
    button.evaluate.return_value={'text':'作者\n第1季 · 第114集\n1 GB','titles':['牧神记'],'unlocked':False}
    card=MagicMock()
    card.get_by_role.return_value.element_handle=AsyncMock(return_value=button)
    page=MagicMock()
    page.locator.return_value.nth.return_value=card
    with pytest.raises(reader.CandidateChanged):
        asyncio.run(reader.open_card(page,0,{'id':'different','unlocked':False}))
    button.click.assert_not_called()
