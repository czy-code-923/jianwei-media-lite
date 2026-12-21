from collections import OrderedDict

from orchestrator import lite_emby


def test_playback_prewarm_reuses_unambiguous_engine_for_same_device_and_host(monkeypatch):
    monkeypatch.setattr(lite_emby, '_playback_agents', OrderedDict())
    first = ('emby', 'viewer', 'device', 'play.example', '192.0.2.1', '/emby/')
    other_line = first[:-1] + ('/emby/line/direct/',)
    roaming = first[:-2] + ('2001:db8::1', first[-1])
    lite_emby.remember_media_agent(first, 'fixture-video/1')
    assert lite_emby.known_media_agent(other_line) == 'fixture-video/1'
    assert lite_emby.known_media_agent(roaming) == 'fixture-video/1'
    assert lite_emby.known_media_agent(first[:3] + ('other.example',) + first[4:]) is None
    assert lite_emby.known_media_agent(first[:2] + ('other-device',) + first[3:]) is None

    lite_emby.remember_media_agent(other_line, 'fixture-other-engine/2')
    assert lite_emby.known_media_agent(roaming) is None
    assert lite_emby.known_media_agent(first[:-1] + ('/emby/line/sichuan/',)) is None
    assert lite_emby.known_media_agent(first) == 'fixture-video/1'


def test_playback_prewarm_ignores_expired_engine_after_network_change(monkeypatch):
    clock = [100]
    monkeypatch.setattr(lite_emby, '_playback_agents', OrderedDict())
    monkeypatch.setattr(lite_emby.time, 'monotonic', lambda: clock[0])
    first = ('emby', 'viewer', 'device', 'play.example', '192.0.2.1', '/emby/')
    second = first[:-2] + ('2001:db8::1', first[-1])
    lite_emby.remember_media_agent(first, 'fixture-video/1')
    clock[0] += 1801
    assert lite_emby.known_media_agent(second) is None
