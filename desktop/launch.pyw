"""Separate desktop entry point using the authoritative backend on Expansion."""
from pathlib import Path
import os
import sys

BASE=Path(__file__).resolve().parent.parent
BACKEND=BASE/'backend'
TEMP=BASE/'runtime'/'temp'
TEMP.mkdir(parents=True,exist_ok=True)
os.environ['TEMP']=str(TEMP)
os.environ['TMP']=str(TEMP)
os.environ['PYTHONDONTWRITEBYTECODE']='1'
sys.dont_write_bytecode=True
sys.path.insert(0,str(BACKEND))
os.chdir(BACKEND)
from stratten_oak.desktop import main
main()
