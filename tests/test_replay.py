import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import threading
import time
import unittest

from replay_core import Recorder, Setup, Store, add_demo, bucket_series, export_csv, model_names, parse_gpu, safe_inference_event, validate_origin


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'fleet.sqlite'
        self.s=Store(self.path)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def test_two_same_named_cards_stable_pci_and_missing_values(self):
        csv='GPU-b, 00000000:05:00.0, NVIDIA GeForce RTX 3050, 0, 2, 6144, 32, [N/A]\nGPU-a, 00000000:01:00.0, NVIDIA GeForce RTX 3050, 99, 6000, 6144, 41, 68'
        rows=parse_gpu(csv)
        self.assertEqual([r[0] for r in rows],['GPU-a','GPU-b'])
        self.assertEqual(rows[1][3],0)
        self.assertIsNone(rows[1][-1])
        self.assertEqual(parse_gpu('invalid'),[])

    def test_sampler_peak_and_gap_stay_visible(self):
        seg=bucket_series([(0,0),(.01,99),(.02,2),(.03,1),(.5,None),(4,45),(8,50)],0,9,4,1)
        self.assertIn((.01,99),seg[0])
        self.assertEqual(seg[1:], [[(4,45)],[(8,50)]])

    def test_temu_filters_prompt_history_and_unexpected_events(self):
        sample={'seq':12,'timestamp_ms':101000,'kind':'inference_complete','model':'qwen','latency_ms':750,
                'prompt':'private','stderr':'private','message':'private'}
        val=safe_inference_event(sample,100,2)
        self.assertEqual(val[:4],(1,'inference_complete','Request completed · qwen',750))
        self.assertNotIn('private',str(val))
        self.assertIsNone(safe_inference_event(sample,102,2))
        self.assertIsNone(safe_inference_event(dict(sample,kind=['MCP']),100,2))

    def test_endpoints_and_loaded_models(self):
        validate_origin('http://127.0.0.1:1234')
        validate_origin('https://[::1]:1234')
        for value in ('https://example.com','http://127.0.0.1@example.com','http://localhost/else',
                      'http://user@localhost','http://localhost?secret=1','ftp://localhost'):
            with self.assertRaises(ValueError): validate_origin(value)
        self.assertEqual(model_names('LM Studio',{'models':[{'key':'loaded','loaded_instances':[{}]},
                                                            {'key':'downloaded','loaded_instances':[]}]}),{'loaded'})
        self.assertEqual(model_names('Ollama',{'models':[{'name':'running'}]}),{'running'})

    def test_saved_demo_and_export(self):
        sid=add_demo(self.s)
        self.assertEqual(self.s.session(sid)['demo'],1)
        self.assertEqual(len(self.s.readings(sid)),242)
        self.s.event(sid,121,'Session','marker','=SAFE-TEST')
        output=self.path.with_suffix('.csv')
        export_csv(self.s,sid,output)
        self.assertIn("'=SAFE-TEST",output.read_text())
        self.assertIn('inference_complete',output.read_text())
        self.assertEqual(os.stat(output).st_mode & 0o777,0o600)
        with self.assertRaises(ValueError): export_csv(self.s,sid,self.path)

    def test_record_gpu_and_local_http_and_temu_end_to_end(self):
        touched=[]
        class Fixture(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*args): pass
            def do_GET(self):
                path=self.path
                touched.append(path)
                if path=='/api/swarm/tail':
                    event={'seq':42,'timestamp_ms':time.time_ns()//1_000_000,'kind':'inference_complete',
                           'model':'fixture','latency_ms':900,'stdout':'PRIVATE-CONTENT'}
                    self.send_response(200)
                    self.send_header('Content-Type','text/event-stream')
                    self.send_header('Connection','close')
                    self.end_headers()
                    line=('data: '+json.dumps(event)+'\n\n').encode()
                    self.wfile.write(line+line)
                    self.wfile.flush()
                elif path=='/api/v1/models':
                    body=json.dumps({'models':[{'key':'fixture lm','loaded_instances':[{}]}]}).encode()
                    self.send_response(200)
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path=='/api/ps':
                    body=b'{"models":[{"name":"fixture ollama"}]}'
                    self.send_response(200)
                    self.send_header('Content-Length',str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)
        server=ThreadingHTTPServer(('127.0.0.1',0),Fixture)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        origin=f'http://127.0.0.1:{server.server_port}'
        def fake_gpu():
            return [('GPU-a','01:00.0','3050',8,192,6144,36,12),
                    ('GPU-b','05:00.0','3050',41,5200,6144,49,38)],None
        rec=Recorder(self.path,'real recorder over fixtures',Setup(.5,(('Temu Borg',origin),('LM Studio',origin),('Ollama',origin))),fake_gpu)
        try:
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                events=self.s.events(rec.sid)
                if {e['source'] for e in events}=={'Temu Borg','LM Studio','Ollama'} and any(e['kind']=='inference_complete' for e in events):
                    break
                time.sleep(.03)
            self.assertEqual(rec.error,None)
        finally:
            rec.stop()
            self.assertTrue(rec.done.wait(5))
            server.shutdown()
            server.server_close()
        events=self.s.events(rec.sid)
        self.assertTrue(self.s.session(rec.sid)['end'])
        self.assertGreaterEqual(len(self.s.readings(rec.sid)),2)
        self.assertEqual(sum(e['kind']=='inference_complete' for e in events),1)
        self.assertTrue(any(e['latency']==900 for e in events))
        self.assertTrue(any('fixture lm' in e['text'] for e in events))
        self.assertTrue(any('fixture ollama' in e['text'] for e in events))
        self.assertNotIn('PRIVATE-CONTENT',str([tuple(e) for e in events]))
        self.assertEqual(set(touched),{'/api/swarm/tail','/api/v1/models','/api/ps'})


if __name__=='__main__':
    unittest.main()
