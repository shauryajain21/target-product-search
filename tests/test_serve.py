import logging

from tps.modal_volume import reload_volume


def test_volume_reload_conflict_is_non_fatal(caplog):
    class FailingVolume:
        def reload(self):
            raise RuntimeError("there are open files preventing the operation")

    with caplog.at_level(logging.WARNING):
        assert reload_volume(FailingVolume()) is False

    assert "continuing with loaded index" in caplog.text
