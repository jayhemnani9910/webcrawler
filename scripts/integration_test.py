"""Simple integration check that verifies the OTSD endpoint is reachable.

This script will:
- query the OTSD simulator /ots/submit with a test payload and fetch the proof
"""
import requests
import time
import sys

def check_otsd(base='http://127.0.0.1:8080'):
    print('Checking OTSD at', base)
    try:
        r = requests.post(base + '/ots/submit', data=b'test-proof', timeout=10)
    except Exception as e:
        print('OTSD request failed', e)
        return False
    if r.status_code not in (200,201):
        print('OTSD submit failed', r.status_code, r.text)
        return False
    pid = r.json().get('id')
    if not pid:
        print('OTSD missing id')
        return False
    pr = requests.get(base + '/ots/proof/' + pid, timeout=10)
    if pr.status_code != 200:
        print('Failed to fetch proof', pr.status_code)
        return False
    print('OTSD ok, proof size', len(pr.content))
    return True

def main():
    # give services a moment to come up
    time.sleep(2)
    if not check_otsd():
        print('OTSD check failed')
        sys.exit(2)
    print('Integration checks passed')

if __name__ == '__main__':
    main()
