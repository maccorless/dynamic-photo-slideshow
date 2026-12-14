import sys, logging, warnings, time
warnings.filterwarnings("ignore"); sys.path.insert(0,"/Applications/PhotoSlideshow")
from voice_command_service import VoiceCommandService
class Ctl:
    def __init__(self): self.calls=[]; self.display_manager=None
    def __getattr__(self, n):
        if n.startswith('_'): raise AttributeError(n)
        return lambda *a, **k: self.calls.append(n)
cfg={"voice_commands_enabled":True,"voice_confidence_threshold":0.8,
     "voice_next_keywords":"next,forward,advance","voice_back_keywords":"back,previous,backward",
     "voice_pause_keywords":"pause,stop,halt","voice_resume_keywords":"resume,play,go,start"}
c=Ctl(); svc=VoiceCommandService(c, cfg)
print("service available (no mic):", svc.is_available(), "| status:", {k:v for k,v in svc.get_status().items() if k in ("available","listening")})
from voice_command_matcher import VoiceCommandMatcher
svc.command_matcher = svc.command_matcher or VoiceCommandMatcher()
svc.was_playing_before_command = False
c.is_playing = True
svc._schedule_command_execution = lambda cmd, kw: c.calls.append(("exec",cmd))
for phrase in ["next","go forward please","previous photo","pause","stop","resume","play","banana","advance"]:
    before=len(c.calls); svc._process_voice_command(phrase)
    print(f"  {phrase!r:22} -> {c.calls[before:] or 'ignored'}")
