from types import SimpleNamespace

import pytest

from orchestrator import adapters, config, episode_lookup, library_routes, workflow

ROOT = '/media/jianwei/catalog/chinese_tv'
PRIVATE = '/media/jianwei/private/library'


def episode(n, root=ROOT, **changes):
    return dict(Id=str(n), SeriesId='show', Type='Episode', IndexNumber=n, ParentIndexNumber=1,
                Path=f'{root}/Show/Season 01/{n}.strm') | changes


class Native:
    def __init__(self, *, precise=False, paginate=True):
        self.requests = []
        self.precise = precise
        self.paginate = paginate

    def api(self, method, path, *, params):
        assert method == 'GET'
        self.requests.append((path, params))
        if path == '/Items':
            assert params['ParentId'] == 'show'
            rows = [episode(1117)] if self.precise else [episode(1117, SeriesId='other')]
            return SimpleNamespace(json=lambda: {'Items': rows, 'TotalRecordCount': 1})
        assert path == '/Shows/show/Episodes'
        start = params['StartIndex'] if self.paginate else 0
        assert params['Limit'] <= episode_lookup.PAGE
        rows = [episode(n + 1) for n in range(start, min(1117, start + params['Limit']))]
        return SimpleNamespace(json=lambda: {'Items': rows, 'TotalRecordCount': 1117})


def test_exact_native_path_for_long_season_avoids_listing_whole_series(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    local = tmp_path / 'library/catalog/chinese_tv/Show/Season 01/1117.strm'
    paths = set(workflow.emby_paths([local]))
    assert paths == {episode(1117)['Path']}
    emby = Native(precise=True)
    assert episode_lookup.lookup(emby, 'show', 1, native_paths=paths) == [episode(1117)]
    assert len(emby.requests) == 1
    assert emby.requests[0][1]['Path'] == episode(1117)['Path']


def test_wrong_series_cannot_win_exact_lookup_and_long_season_is_paged():
    emby = Native()
    assert episode_lookup.lookup(emby, 'show', 1, native_paths={episode(1117)['Path']}) == [episode(1117)]
    assert emby.requests[-1][1]['StartIndex'] == 1024
    assert episode_lookup.lookup(emby, 'show', 1, native_paths={episode(n)['Path'] for n in (1, 800)}) == [
        episode(1), episode(800)]
    assert emby.requests[-1][1]['StartIndex'] == 768


def test_single_episode_number_is_verified_instead_of_assuming_row_position():
    emby = Native()
    assert episode_lookup.lookup(emby, 'show', 1, number=1117) == [episode(1117)]
    assert len(emby.requests) == 1
    assert episode_lookup.lookup(emby, 'show', 1, number=1118) == []
    assert episode_lookup.lookup(emby, 'show', 2, number=1117) == []


def test_ignored_page_offsets_defer_instead_of_scheduling_another_download():
    emby = Native(paginate=False)
    with pytest.raises(adapters.Deferred, match='重复'):
        episode_lookup.lookup(emby, 'show', 1, number=1117)
    assert len(emby.requests) == 3


def test_missing_pages_cannot_look_like_an_absent_episode(monkeypatch):
    monkeypatch.setattr(episode_lookup, 'PAGE_LIMIT', 1)
    with pytest.raises(adapters.Deferred, match='未读全'):
        episode_lookup.lookup(Native(), 'show', 1, native_paths={episode(1117)['Path']})


def test_private_library_cannot_satisfy_public_lookup(monkeypatch):
    emby = object.__new__(adapters.Emby)
    identity = dict(source='tmdb', media_id=123, media_type='movie')
    private = dict(Id='secret', Path=PRIVATE + '/Show', ProviderIds={'Tmdb': '123'})
    ordinary = dict(Id='normal', Path=ROOT + '/Show', ProviderIds={'Tmdb': '123'})
    monkeypatch.setattr(library_routes, 'target', lambda identity: {'paths': [PRIVATE]})
    def get(method, path, params):
        return SimpleNamespace(json=lambda: {'Items': [private, ordinary]})
    monkeypatch.setattr(emby, 'api', get)
    assert emby.find(identity) == [ordinary]
    assert emby.find(identity | {'library_id': 'secret'}) == [private]
    assert not episode_lookup.in_library({'MediaSources': [{'Path': PRIVATE + '/Show'}]})
