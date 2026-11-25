"""The WebKit bridge hands us Foundation objects; they must become plain Python."""
from Foundation import NSArray, NSDictionary, NSMutableDictionary, NSNull, NSNumber

from helm.ui_window import _to_py


def test_nested_foundation_objects_convert():
    args = NSMutableDictionary.dictionaryWithDictionary_({"rec_id": NSNumber.numberWithInt_(3),
                                                          "allow_system": NSNumber.numberWithBool_(True),
                                                          "apps": NSArray.arrayWithArray_(["Notes", "Mail"]),
                                                          "answers": NSDictionary.dictionaryWithDictionary_({"dest": "Documents/School"}),
                                                          "nothing": NSNull.null(), "ratio": NSNumber.numberWithDouble_(0.5)})
    msg = NSDictionary.dictionaryWithDictionary_({"id": NSNumber.numberWithInt_(7), "method": "save_profile", "args": args})
    out = _to_py(msg)
    assert out == {"id": 7, "method": "save_profile", "args": {"rec_id": 3, "allow_system": True, "apps": ["Notes", "Mail"],
                                                               "answers": {"dest": "Documents/School"}, "nothing": None, "ratio": 0.5}}
    assert type(out["args"]) is dict and type(out["args"]["apps"]) is list and out["args"]["allow_system"] is True


def test_empty_args_stay_a_dict():
    msg = NSDictionary.dictionaryWithDictionary_({"id": NSNumber.numberWithInt_(1), "method": "get_state",
                                                  "args": NSDictionary.dictionary()})
    assert _to_py(msg)["args"] == {}


def test_dispatch_tolerates_non_dict_args(cfg):
    from helm.api import Api
    res = {}
    Api(cfg, lambda e, d: None, lambda i, r: res.__setitem__(i, r)).dispatch(1, "get_state", "{}")
    assert res[1]["ok"] is True
