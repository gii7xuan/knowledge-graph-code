"""Create a neutral ontology draft; importing this module never writes data."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))

from ontologyBuild.domain_context import empty_ontology, domain_of
from review_agent.ontology_guard import validate_ontology


def build_draft(base=None, *, domain=None):
    draft=deepcopy(base) if base is not None else empty_ontology(domain)
    if domain and draft.get('domain') and domain_of(draft)!=domain_of(domain) and any(
            draft.get(k) for k in ('classes','object_properties','data_properties')):
        raise ValueError('explicit domain differs from supplied base ontology')
    draft['domain']=domain_of(domain,draft)
    result=validate_ontology(draft)
    if not result['valid']:raise ValueError('invalid ontology draft: '+json.dumps(result['errors'],ensure_ascii=False))
    return draft


def main(argv=None):
    parser=argparse.ArgumentParser(description='Create an empty draft or validate caller-supplied ontology JSON; no built-in domain classes')
    parser.add_argument('--input',type=Path)
    parser.add_argument('--domain',help='Optional corpus domain identifier; never inferred from a built-in vocabulary')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--overwrite',action='store_true')
    args=parser.parse_args(argv)
    base=json.loads(args.input.read_text(encoding='utf-8')) if args.input else None
    draft=build_draft(base,domain=args.domain)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('w' if args.overwrite else 'x',encoding='utf-8') as f:
        json.dump(draft,f,ensure_ascii=False,indent=2)
    print('Draft saved; not reviewed or published: '+str(args.output))


if __name__=='__main__':main()
