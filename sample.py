import json, pathlib, random
random.seed(7)
ids = set(open('data/corpus/mining_set.txt').read().split())
fs = [f for f in pathlib.Path('data/interim/transcripts').glob('*.json') if f.stem in ids]
with open('sample.txt', 'w', encoding='utf-8') as out:
    for f in random.sample(fs, 3):
        d = json.loads(f.read_text(encoding='utf-8'))
        out.write(f"\n{'='*70}\n{d['call_id']}  {d['duration_s']}s  {d['turn_count']} turns\n{'='*70}\n")
        for t in d['turns']:
            if not t['is_ivr']:
                out.write(f"{t['speaker']:>6}: {t['text']}\n")
print("written to sample.txt")