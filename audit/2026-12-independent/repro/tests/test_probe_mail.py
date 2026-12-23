import pytest
from tests.test_link_protocol import *  # noqa
from tests.test_link_protocol import _hello_bytes
from tests.test_link_inventory_auth import _two_nodes_with_completed_hello, _signed_empty_request
def test_probe_known_peer_signs_letter_as_another_node(tmp_path, clock):
    alice=spawn_node(tmp_path,"alice"); bob=spawn_node(tmp_path,"bob"); victim=spawn_node(tmp_path,"victim")
    b=LinkNode(identity=bob.identity); b.handle_hello(_hello_bytes(LinkNode(identity=alice.identity),clock=clock))
    forged=build_link_message(signing_identity=alice.identity.signing_key,home_node_fingerprint=victim.fingerprint,local_user_id="sysop",
        recipient_home_node_fingerprint=bob.fingerprint,recipient_local_user_id="bob",confidentiality_tier="tier1_home_node_key",ciphertext=b"x",created_at=clock.now_iso())
    try:
        print("ACCEPTED", b.handle_events(alice.fingerprint,[forged.to_dict()]))
    except LinkProtocolError as e: print("REFUSED",e)
    finally: alice.close(); bob.close(); victim.close()
def test_probe_inventory(tmp_path, clock):
    alice,bob,an,bn=_two_nodes_with_completed_hello(tmp_path,clock); m=spawn_node(tmp_path,"mallory")
    r=_signed_empty_request(signing_identity=alice.identity.signing_key,requester_fingerprint=m.fingerprint,responder_fingerprint=bob.fingerprint,created_at=clock.now_iso())
    try: print("ANSWERED",bn.handle_inventory_request(alice.fingerprint,r))
    except LinkProtocolError as e: print("REFUSED",e)
    try: print("ANSWERED now",bn.handle_inventory_request(alice.fingerprint,r,now_iso=clock.now_iso()))
    except LinkProtocolError as e: print("REFUSED now",e)
    finally: alice.close(); bob.close(); m.close()
