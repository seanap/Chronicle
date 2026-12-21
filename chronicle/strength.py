"""Use Garmin's published Python client models and its bundled exercise catalog."""
from functools import lru_cache
from importlib.metadata import version
import math
import re

def key(s):
    return re.sub("[^a-z0-9]+"," ",str(s).lower()).strip()

@lru_cache(maxsize=1)
def catalog():
    from garminconnect.exercises import EXERCISES
    return {(e["category"],e["exercise"]): e for e in EXERCISES}

def lookup(name):
    if not isinstance(name,str) or not 1<=len(name)<=100:
        raise ValueError("Select an exercise from exercises")
    if ":" in name:
        hit=catalog().get(tuple(name.split(":")))
        if hit:return hit
    else:
        hits=[e for e in catalog().values() if key(name) in (key(e["name"]),key(e["display_name"]))]
        if len(hits)==1:return hits[0]
    raise ValueError("Use the exact category:exercise ID from exercises")

def exercises(q):
    from garminconnect import Garmin,workout
    term=key(q.get("search",""))
    muscle=key(q.get("muscle",""))
    equipment=key(q.get("equipment",""))
    limit,offset=q.get("limit",8),q.get("offset",0)
    if type(limit)!=int or type(offset)!=int or not 1<=limit<=20 or not 0<=offset<=10000:raise ValueError()
    result=[]
    for (category,slug),e in catalog().items():
        label=e["display_name"]
        if term not in key(e["name"]+" "+label+" "+slug):continue
        if muscle and muscle not in map(key,e["primary_muscles"]):continue
        if equipment and equipment not in map(key,e["equipment"]):continue
        result.append([category+":"+slug,label,e["primary_muscles"],e["equipment"]])
    result.sort(key=lambda r:(key(r[1])!=term,len(r[1]),r[1]))
    return dict(source="garminconnect "+version("garminconnect"),catalog_size=len(catalog()),matches=len(result),
       fields=["exercise","name","primary_muscles","equipment"],rows=result[offset:offset+limit],
       parameters=["exercise","reps OR seconds","kg","instructions","rest_s","sets","superset"],
       supported=[n for n in ("create_strength_exercise_step","create_strength_timed_step","create_repeat_group","create_strength_rest_step") if callable(getattr(workout,n,None))],
       upload=callable(getattr(Garmin,"upload_strength_workout",None)),
       example={"type":"strength","label":"Gym","steps":[{"sets":3,"superset":[{"exercise":"Barbell Bench Press","kg":40,"reps":8},{"exercise":"Plank","seconds":30}],"rest_s":60}]})

def count(n,hi):
    if type(n)!=int or not 1<=n<=hi:raise ValueError("Invalid repetitions, duration or sets")
    return n

def expand(steps):
    if not isinstance(steps,list) or not 1<=len(steps)<=30:raise ValueError("Expected strength steps")
    def unit(s):
        if not isinstance(s,dict) or set(s)-{"exercise","reps","seconds","kg","instructions"} or ("seconds" in s)==("reps" in s):
            raise ValueError("Specify one of reps or seconds per exercise")
        e=lookup(s["exercise"])
        count(s["reps"],250) if "reps" in s else count(s["seconds"],3600)
        if "kg" in s and (type(s["kg"]) not in (int,float) or not 0<s["kg"]<=1000 or not math.isfinite(s["kg"])):raise ValueError("Invalid kilograms")
        note=s.get("instructions","")
        if not isinstance(note,str) or len(note)>120 or not all(ch.isprintable() for ch in note):raise ValueError("Invalid instructions")
        return dict(s,exercise=e["category"]+":"+e["exercise"])
    out=[]
    for s in steps:
        if not isinstance(s,dict):raise ValueError()
        sets=count(s.get("sets",1),20)
        rest=count(s["rest_s"],1800) if "rest_s" in s else None
        if set(s)=={"rest_s"}:out.append(s)
        else:
            if "superset" in s:
                if set(s)-{"sets","superset","rest_s"} or not isinstance(s["superset"],list) or not 2<=len(s["superset"])<=6:raise ValueError("Invalid superset")
                group=[unit(x) for x in s["superset"]]
            else:group=[unit({k:v for k,v in s.items() if k not in ("sets","rest_s")})]
            for i in range(sets):
                out.extend(group)
                if rest and i+1<sets:out.append(dict(rest_s=rest))
        if len(out)>50:raise ValueError("Limit workouts to 50 expanded steps")
    if not any("exercise" in x for x in out):raise ValueError("No exercises")
    return out

def payload(record):
    from garminconnect import workout as w
    steps=[]
    duration=0
    for n,s in enumerate(expand(record["structured_steps"]),1):
        if "rest_s" in s:
            steps.append(w.create_strength_rest_step(s["rest_s"],n))
            duration+=s["rest_s"]
            continue
        cat,name=s["exercise"].split(":")
        function=w.create_strength_timed_step if "seconds" in s else w.create_strength_exercise_step
        steps.append(function(cat,n,s.get("seconds",s.get("reps")),exercise_name=name,weight_kg=s.get("kg"),description=s.get("instructions")))
        duration+=s.get("seconds",3*s.get("reps",0))
    sport=w.StrengthWorkout.model_fields["sportType"].default_factory()
    segment=w.WorkoutSegment(segmentOrder=1,sportType=sport,workoutSteps=steps)
    return w.StrengthWorkout(workoutName=record["label"],estimatedDurationInSecs=duration,workoutSegments=[segment]).to_dict()
