"""Cross-platform host contracts. No Docker installation or provider login required."""
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.chronicle_install import base,cli,deployment as deploy,recovery


def valid():
    return dict(schema=1,project="chronicle-abcdef012345",app=base.REPO+"@sha256:"+"0"*64,
        agent=None,volume="ba9876543210",identity="ba9876543211",port=1609,sources=["garmin"],
        tz="UTC",access="read",descriptions=False,remote=False,active=True)


class Host(unittest.TestCase):
    def test_local_cli_discovery_and_failure_format(self):
        # New process with no PATH, no .env, no site packages, no credentials.
        folder=Path(__file__).resolve().parents[1]
        env=dict(os.environ,PATH="",PYTHONPATH="malicious")
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            run=subprocess.run([sys.executable,"-IS",str(folder/"scripts/chronicle_ctl.py"),"doctor","--home",str(root/"test")],
                               env=env,cwd=root,capture_output=True,timeout=30)
            result=json.loads(run.stdout)
            self.assertEqual(run.returncode,2)
            self.assertEqual(result["code"],"docker_missing")
            self.assertFalse(result["host"]["docker_cli"])
            self.assertFalse((root/"test").exists())
            self.assertNotIn(str(root),str(result))

    def test_native_arch_and_port(self):
        for host,want in {"x86_64":"amd64","AMD64":"amd64","aarch64":"arm64","arm64":"arm64","i386":"unknown"}.items():
            self.assertEqual(base.architecture(host),want)
        with socket.socket() as s:
            s.bind(("127.0.0.1",0))
            s.listen()
            self.assertFalse(base.port_free(s.getsockname()[1]))
            with self.assertRaises(base.Problem):
                cli.select_port(s.getsockname()[1])

    def test_installation_ownership(self):
        with tempfile.TemporaryDirectory() as td:
            home=Path(td).resolve()/"install"
            self.assertEqual(base.install_home(home,True),home)
            with self.assertRaises(base.Problem):
                base.install_home(base.ROOT/"data",True)
            if os.name!="nt":
                link=home.parent/"alias"
                link.symlink_to(home,target_is_directory=True)
                with self.assertRaises(base.Problem):
                    base.install_home(link)
                home.chmod(0o755)
                with self.assertRaises(base.Problem):
                    base.install_home(home)
        with patch.object(deploy,"containers",return_value=[dict(project=valid()["project"],owner="",role=base.WORKER)]):
            with self.assertRaises(base.Problem):
                deploy.owned(valid())

    def test_context_refuses_remote_and_never_runs_compose(self):
        with patch.dict(os.environ,{"DOCKER_HOST":"ssh://user@example.invalid","DOCKER_CONTEXT":""}),\
            patch.object(base.shutil,"which",return_value="/docker"),patch.object(base,"command") as run:
            with self.assertRaises(base.Problem):
                base.engine()
            run.assert_not_called()

    def test_metadata_cannot_select_an_arbitrary_image_or_mount(self):
        c=valid()
        self.assertEqual(base.validate(c),c)
        for key,bad in (("app","evil.test/chronicle:latest"),("app","chronicle-candidate:demo"),
                        ("volume","../../docker.sock"),("port",True),("port",80),
                        ("project","--evil"),("sources",["exec"]),("tz","\u0024{SECRET}"),
                        ("identity","bad"),("access","write_all"),("role","admin")):
            with self.subTest(key=key), self.assertRaises(base.Problem):
                base.validate(dict(c,**{key:bad}))

    def test_safe_reporting_and_noninteractive_failures(self):
        secret="not-for-output"
        bad=RuntimeError(secret)
        with patch.object(cli,"perform",side_effect=bad),contextlib.redirect_stdout(io.StringIO()) as out,patch.object(cli.os,"umask"):
            self.assertEqual(cli.main(["doctor"]),2)
        self.assertNotIn(secret,out.getvalue())
        self.assertNotIn(secret,str(cli.diagnostic(valid(),dict(arch="amd64",engine="28.2.1",compose="2.39"),
            dict(services={},ready=True,logs=secret,identity=secret,sources=[secret],port=secret))))
        with self.assertRaises(base.Problem):
            cli.choose_source("garmin,implicit")


class Project(unittest.TestCase):
    def test_single_private_project(self):
        c=valid()
        spec=deploy.compose_config(c)
        services=spec["services"]
        self.assertEqual(set(services),set(base.ROLES))
        api=services[base.API]
        self.assertEqual(api["ports"],["127.0.0.1:1609:1609"])
        self.assertEqual(set(spec["volumes"]),{"state"})
        for service in services.values():
            self.assertEqual(service["image"],c["app"])
            self.assertEqual(service["volumes"],["state:/app/state"])
            self.assertNotIn("env_file",service)
            self.assertNotIn("build",service)
            self.assertEqual(service["environment"]["ENABLE_COACH"],"true")
            for flag in ("ENABLE_EDITOR_AI","ENABLE_AGENT_CONTROL_API","ENABLE_GARMIN","CHRONICLE_STRAVA_WRITES"):
                self.assertEqual(service["environment"][flag],"false")

    def test_isolated_agent_profiles(self):
        for mode in ("read","plan","deliver"):
            c=dict(valid(),remote=True,access=mode,agent=base.REPO+"@sha256:"+"b"*64)
            services=deploy.compose_config(c)["services"]
            agent=services[base.AGENT]
            self.assertEqual(agent["volumes"],["identity:/var/lib/sentinelx","socket:/var/lib/chronicle-coach:ro"])
            self.assertEqual(agent["user"],"10001:10001")
            self.assertEqual(agent["environment"],{"CHRONICLE_SENTINEL_PROFILE":mode})
            self.assertFalse(set(agent) & {"privileged","ports","network_mode","devices","build","env_file","extra_hosts"})
            for role,service in services.items():
                self.assertTrue(service["read_only"])
                self.assertEqual(service["cap_drop"],["ALL"])
                self.assertEqual(service["security_opt"],["no-new-privileges:true"])
                self.assertEqual(service["networks"],[role])
            worker=services[base.WORKER]["environment"]
            self.assertEqual(worker["COACH_SENTINEL_UID"],"10001")
            self.assertEqual(worker["COACH_SENTINEL_WRITES"],str(mode!="read").lower())
            self.assertEqual(worker["ENABLE_COACH_GARMIN_SYNC"],str(mode=="deliver").lower())
            self.assertNotIn("COACH_SENTINEL_UID",services[base.API]["environment"])
            self.assertNotIn("docker.sock",json.dumps(services))

    def test_failed_generation_restores_prior_stack(self):
        c=valid()
        new=dict(c,app=base.REPO+"@sha256:"+"1"*64)
        with tempfile.TemporaryDirectory() as tmp,patch.object(recovery,"stop"),\
            patch.object(recovery,"snapshot",return_value="private"),\
            patch.object(recovery,"recover_data",return_value=dict(c,volume="0"*12)),\
            patch.object(recovery,"up",side_effect=[base.Problem("health","unhealthy"),True]) as start:
            home=Path(tmp)
            with self.assertRaises(base.Problem) as error:
                recovery.swap(home,c,new,copy=True)
            self.assertEqual(error.exception.details["code"],"rolled_back")
            self.assertEqual(base.read_file(home/"install.json"),c)
            self.assertNotEqual(start.call_args_list[0].args[1]["volume"],c["volume"])
            self.assertEqual(start.call_args_list[1].args[1],c)
            self.assertFalse((home/"pending.json").exists())

    def test_tampered_archive_fails_before_extraction(self):
        c=valid()
        with tempfile.TemporaryDirectory() as tmp,patch.object(recovery,"output",return_value="present"),\
            patch.object(recovery,"local_image"),patch.object(recovery,"volume") as volume:
            folder=Path(tmp)
            base.atomic(folder/"backup.json",dict(sha256="0"*64,config=c))
            (folder/"state.tar").write_bytes(b"modified")
            with self.assertRaises(base.Problem) as err:
                recovery.recover_data(c,folder,False,"arm64")
            self.assertEqual(err.exception.details["code"],"checksum")
            volume.assert_not_called()
