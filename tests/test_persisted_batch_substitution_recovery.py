"""Persisted batch IDs retain disclosures and share endpoint recovery facts."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-persisted-batch-")
import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import spendguard
from test_successor_request_doors import (
    SuccessorDoorTransport, successor_door_offline,
    SUCCESSOR_DOOR_SCHEDULED as OLD, SUCCESSOR_DOOR_EMBED_OLD as EMBED_OLD,
    SUCCESSOR_DOOR_NEW as CURRENT,
    SUCCESSOR_DOOR_PROMPT as PROMPT, SUCCESSOR_DOOR_INTENT as INTENT,
    SUCCESSOR_DOOR_BEFORE as BEFORE,
)
from spendguard.generate.execution import embeddings, submit
from spendguard.store.call_corpus import callio
from spendguard.store.reference_data import models
import spendguard.store.call_corpus as corpus
INPUT_ID, OUTPUT_ID = 'review-input', 'review-output'
SUCCESS, FAILURE, MISSING = 'success', 'invalid_request_error', 'model_not_found'
CHAT_ENDPOINT, EMBED_ENDPOINT = '/v1/chat/completions', '/v1/embeddings'

class PersistedCollectionTransport(SuccessorDoorTransport):
    def __init__(self, old):
        super().__init__(rejected=[old])
        self.result_kind, self.endpoint = SUCCESS, CHAT_ENDPOINT
        self.client.batches.retrieve = self.retrieve
        self.client.files.with_streaming_response = SimpleNamespace(content=self.content)

    def retrieve(self, batch_id):
        return SimpleNamespace(status='completed', endpoint=self.endpoint,
            input_file_id=INPUT_ID, output_file_id=OUTPUT_ID if self.result_kind == SUCCESS else None,
            error_file_id=OUTPUT_ID if self.result_kind != SUCCESS else None,
            request_counts=SimpleNamespace(total=len(self.uploaded), completed=len(self.uploaded), failed=0))

    @contextlib.contextmanager
    def content(self, file_id):
        if file_id == INPUT_ID:
            rows = self.uploaded
        else:
            rows=[]
            for request in self.uploaded:
                if self.result_kind != SUCCESS:
                    body={'error':{'code':self.result_kind, 'message':self.result_kind}}
                    status=404 if self.result_kind == MISSING else 400
                elif self.endpoint == EMBED_ENDPOINT:
                    body={'model':request['body']['model'], 'data':[{'index':0, 'embedding':[1.0]}],
                          'usage':{'prompt_tokens':1, 'total_tokens':1}}
                    status=200
                else:
                    body={'model':request['body']['model'], 'choices':[{'message':{'content':PROMPT}}],
                          'usage':{'prompt_tokens':1, 'completion_tokens':1}}
                    status=200
                rows.append({'custom_id':request['custom_id'],
                    'response':{'status_code':status,'body':body} if self.result_kind == SUCCESS else None,
                    'error':body.get('error')})
        payload=''.join(json.dumps(row)+'\n' for row in rows).encode()
        yield SimpleNamespace(iter_bytes=lambda:iter([payload]))


def test_persisted_batch_disclosures_and_shared_recovery():
    for embedding in (False, True):
        old = EMBED_OLD if embedding else OLD
        models.clear_fact(old, 'model_not_found:openai')
        transport=PersistedCollectionTransport(old)
        transport.endpoint=EMBED_ENDPOINT if embedding else CHAT_ENDPOINT
        with tempfile.TemporaryDirectory() as directory, successor_door_offline(transport, BEFORE):
            path=Path(directory)/'requests.jsonl'
            if embedding:
                submitted=embeddings.embed_batch([PROMPT], old, jsonl_path=path, submit=True, preflight=True)
                batch_id=str(submitted['batch_id'])
                notice=submitted.get('substitution_notice')
            else:
                path.write_text(json.dumps({'custom_id':INTENT,'method':'POST','url':CHAT_ENDPOINT,
                    'body':{'model':old,'messages':[{'role':'user','content':PROMPT}],'max_tokens':1}})+'\n')
                submitted=submit.guarded_submit(path, old, cap_dollars=None, submit=True, preflight=True)
                batch_id=str(submitted)
                notice=getattr(submitted,'substitution_notice',None)
            for result_kind in (SUCCESS, FAILURE, MISSING):
                transport.result_kind=result_kind
                if result_kind == MISSING:
                    # A batch persisted by the older version still names its original model.
                    transport.uploaded[0]['body']['model']=old
                    models.clear_fact(old, 'model_not_found:openai')
                with patch.object(corpus,'resolve__oai_client',return_value=transport.client):
                    collected=list(embeddings.collect_embed_batch(batch_id,intent=INTENT,model=old)) if embedding else list(callio.guarded_collect(batch_id,INTENT,old,client=transport.client))
                rows = [row for row in collected if isinstance(row, tuple)]
                assert rows, collected
                assert all(row[2].get("substitution_notice") == notice for row in rows) if result_kind != MISSING else all(row[2].get("substitution_notice") for row in rows)
                if result_kind == MISSING:
                    assert all(row[2].get("resubmit_payload") for row in rows), rows
                    assert all(row[2]["resubmit_payload"]["body"]["model"] != old for row in rows), rows


def test_legacy_batch_without_audit_reconstructs_or_discloses_unknown():
    for embedding in (False, True):
        old = EMBED_OLD if embedding else OLD
        transport = PersistedCollectionTransport(old)
        transport.endpoint = EMBED_ENDPOINT if embedding else CHAT_ENDPOINT
        transport.uploaded = [{'custom_id': INTENT, 'method': 'POST', 'url': transport.endpoint,
                               'body': {'model': old, 'input': PROMPT} if embedding else
                               {'model': old, 'messages': [{'role': 'user', 'content': PROMPT}]}}]
        with successor_door_offline(transport), patch.object(corpus, 'resolve__oai_client', return_value=transport.client):
            collected = list(embeddings.collect_embed_batch('legacy-submission', intent=INTENT, model=old)) if embedding else list(
                callio.guarded_collect('legacy-submission', INTENT, old, client=transport.client))
        rows = [row for row in collected if isinstance(row, tuple)]
        assert rows and all(row[2].get('substitution_notice') or row[2].get('substitution_history') for row in rows), collected
        for _, _, info in rows:
            if info.get('substitution_notice'):
                assert info['substitution_notice']['requested_model'] == old, info
            else:
                assert info['substitution_history'] == 'unknown: no substitution recorded with this batch', info


def test_embedding_missing_model_collection_supplies_resubmission_facts():
    """Exercise the embedding failure independently of retained notice assertions."""
    transport = PersistedCollectionTransport(EMBED_OLD)
    transport.endpoint, transport.result_kind = EMBED_ENDPOINT, MISSING
    transport.uploaded = [{'custom_id': INTENT, 'method': 'POST', 'url': EMBED_ENDPOINT,
                           'body': {'model': EMBED_OLD, 'input': PROMPT}}]
    models.clear_fact(EMBED_OLD, 'model_not_found:openai')
    with successor_door_offline(transport), patch.object(corpus, 'resolve__oai_client', return_value=transport.client):
        collected = list(embeddings.collect_embed_batch('legacy-recovery', intent=INTENT, model=EMBED_OLD))
    rows = [row for row in collected if isinstance(row, tuple)]
    assert rows and all(row[2].get('resubmit_payload') for row in rows), collected
    for _, _, info in rows:
        request = info['resubmit_payload']
        assert request['body']['model'] != EMBED_OLD and request['body']['input'] == PROMPT, info
        assert request['url'] == EMBED_ENDPOINT and info['substitution_notice']['requested_model'] == EMBED_OLD, info


def test_aggregate_chat_collection_keeps_unknown_legacy_history():
    transport = PersistedCollectionTransport(CURRENT)
    transport.uploaded = [{'custom_id': INTENT, 'method': 'POST', 'url': CHAT_ENDPOINT,
                          'body': {'model': CURRENT, 'messages': [{'role': 'user', 'content': PROMPT}]}}]
    models.clear_fact(CURRENT, 'model_not_found:openai')
    with successor_door_offline(transport), patch.object(callio, '_oai_client', return_value=transport.client):
        for result_kind in (SUCCESS, FAILURE):
            transport.result_kind = result_kind
            result = callio.collect_chat_tasks('legacy-aggregate', INTENT, CURRENT)
            detail = result.get('substitutions', {}).get(INTENT, {})
            assert detail.get('substitution_history') == 'unknown: no substitution recorded with this batch', result


def test_wrapper_batch_notices_survive_restart():
    for embedding in (False, True):
        old = EMBED_OLD if embedding else OLD
        transport = PersistedCollectionTransport(old)
        transport.endpoint = EMBED_ENDPOINT if embedding else CHAT_ENDPOINT
        batch_identity = f'{INTENT}:wrapper:{embedding}'
        transport.client.batches.create = lambda batch_identity=batch_identity, **kw: SimpleNamespace(id=batch_identity)
        with tempfile.TemporaryDirectory() as directory, successor_door_offline(transport):
            path = Path(directory) / 'wrapper.jsonl'
            submitted = (embeddings.embed_batch([PROMPT], old, jsonl_path=path, submit=True, preflight=False)
                         if embedding else submit.submit_chat_tasks([PROMPT], old, intent=INTENT, preflight=False))
            notice = submitted.get('substitution_notice')
            assert notice, submitted
            batch_id = str(submitted['batch_id'])
            # The child has no in-memory BatchIdWithSubstitutions or submit context.
            child = subprocess.run([sys.executable, '-c',
                'import json,sys; from spendguard.store.call_corpus.callio import retained_batch_substitutions; '
                'print(json.dumps(retained_batch_substitutions(sys.argv[1])))', batch_id],
                check=True, capture_output=True, text=True, env=os.environ.copy())
            assert notice in json.loads(child.stdout), child.stdout


def test_terminal_batch_successor_has_no_self_resubmit_payload():
    for embedding in (False, True):
        old = EMBED_OLD if embedding else OLD
        transport = PersistedCollectionTransport(old)
        transport.endpoint = EMBED_ENDPOINT if embedding else CHAT_ENDPOINT
        with tempfile.TemporaryDirectory() as directory, successor_door_offline(transport):
            path = Path(directory) / 'terminal-wrapper.jsonl'
            submitted = (embeddings.embed_batch([PROMPT], old, jsonl_path=path, submit=True, preflight=False)
                         if embedding else submit.submit_chat_tasks([PROMPT], old, intent=INTENT, preflight=False))
            batch_id = str(submitted['batch_id'])
            transport.result_kind = MISSING
            used = transport.uploaded[0]['body']['model']
            models.clear_fact(used, 'model_not_found:openai')
            with patch.object(corpus, 'resolve__oai_client', return_value=transport.client):
                collected = (list(embeddings.collect_embed_batch(batch_id, intent=INTENT, model=old)) if embedding
                             else list(callio.guarded_collect(batch_id, INTENT, old, client=transport.client)))
            rows = [row for row in collected if isinstance(row, tuple)]
            assert rows and all(not row[2].get('resubmit_payload') for row in rows), collected
            assert all(used in row[2].get('recovery_gap', '') for row in rows), collected
            models.clear_fact(used, 'model_not_found:openai')


if __name__ == "__main__":
    from spendguard.manage.admission import gate
    gate.install(register_interpreter=False)
    spendguard.require()
    failures = []
    for check in (test_persisted_batch_disclosures_and_shared_recovery,
                  test_legacy_batch_without_audit_reconstructs_or_discloses_unknown,
                  test_embedding_missing_model_collection_supplies_resubmission_facts,
                  test_aggregate_chat_collection_keeps_unknown_legacy_history,
                  test_wrapper_batch_notices_survive_restart,
                  test_terminal_batch_successor_has_no_self_resubmit_payload):
        try:
            check()
        except Exception as error:
            failures.append(f'{check.__name__}: {error}')
    assert not failures, '\n'.join(failures)
