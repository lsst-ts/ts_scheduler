# This file is part of ts_scheduler.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import logging
import os
import pathlib
import pickle
import unittest
import unittest.mock

import pytest
from lsst.ts.observing import ObservingBlock
from lsst.ts.scheduler.driver import NoNsideError, NoSchedulerError, SurveyTopology
from lsst.ts.scheduler.driver.driver_target import DriverTarget
from lsst.ts.scheduler.utils.test.feature_scheduler_sim import FeatureSchedulerSim
from numpy import full, isfinite, isscalar, nan, radians
from rubin_scheduler.scheduler.basis_functions import StrictBandBasisFunction
from rubin_scheduler.site_models import CloudMap
from rubin_scheduler.utils import m5_flat_sed

# Observation fields the driver is not required to fill, and why. Any other
# field must have a value, otherwise the scheduler, which relies on the
# information in the observations, might silently misbehave.
OPTIONAL_OBSERVATION_FIELDS = {
    "rotSkyPos_desired": "Deprecated in rubin_scheduler.",
    "rotTelPos_backup": "Deprecated in rubin_scheduler.",
    "flush_by_mjd": "Set by the survey; zero means do not flush.",
    "target_name": "Optional, set by the survey.",
    "observation_reason": "Optional, set by the survey.",
}


class TestFeatureSchedulerDriver(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.log = logging.getLogger("TestFeatureSchedulerDriver")
        return super().setUpClass()

    def setUp(self) -> None:
        self.feature_scheduler_sim = FeatureSchedulerSim(
            log=self.log,
        )

        self.files_to_delete = []

    @property
    def driver(self):
        return self.feature_scheduler_sim.driver

    @property
    def start_time(self):
        return self.feature_scheduler_sim.start_time

    @property
    def raw_telemetry(self):
        return self.feature_scheduler_sim.raw_telemetry

    @property
    def models(self):
        return self.feature_scheduler_sim.models

    @property
    def config(self):
        return self.feature_scheduler_sim.config

    def test_configure_scheduler(self):
        self.config.feature_scheduler_driver_configuration["scheduler_config"] = (
            "no_file.py"
        )

        with self.assertRaises(RuntimeError):
            survey_topology = self.driver.configure_scheduler(self.config)

        self.config.feature_scheduler_driver_configuration["scheduler_config"] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "config", "fbs_config_no_nside.py")
        )

        with self.assertRaises(NoNsideError):
            survey_topology = self.driver.configure_scheduler(self.config)

        self.config.feature_scheduler_driver_configuration["scheduler_config"] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "config", "fbs_config_no_scheduler.py")
        )

        with self.assertRaises(NoSchedulerError):
            survey_topology = self.driver.configure_scheduler(self.config)

        self.config.feature_scheduler_driver_configuration["scheduler_config"] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "config", "fbs_config_good.py")
        )

        survey_topology = self.driver.configure_scheduler(self.config)

        for i, survey_name in enumerate(survey_topology.general_propos):
            with self.subTest(survey_name=survey_name):
                self.assertEqual(
                    survey_name, self.driver.scheduler.survey_lists[0][i].survey_name
                )

        assert isinstance(survey_topology, SurveyTopology)
        assert survey_topology.num_general_props != 0
        assert len(survey_topology.general_propos) == survey_topology.num_general_props
        assert len(survey_topology.sequence_propos) == survey_topology.num_seq_props

    def test_select_next_target(self):
        self.configure_scheduler_for_test()

        # Calling select_next_target without calling update_conditions first
        # should raise a RuntimeError exception.
        with self.assertRaises(RuntimeError):
            self.driver.select_next_target()

        targets = self.run_observations(register_observations=True)

        registered_targets = self.driver.schema_converter.opsim2obs(
            filename=self.driver.observation_database_name,
        )

        self.assertGreater(len(targets), 0)
        self.assertEqual(len(targets), len(registered_targets))

        for observed_target, registered_target in zip(targets, registered_targets):
            observed_ra, observed_dec, observed_note = (
                observed_target.observation["RA"][0],
                observed_target.observation["dec"][0],
                observed_target.observation["note"][0],
            )
            target_ra, target_dec, target_note = (
                registered_target["RA"],
                registered_target["dec"],
                registered_target["note"],
            )
            self.assertAlmostEqual(observed_ra, target_ra)
            self.assertAlmostEqual(observed_dec, target_dec)
            self.assertEqual(observed_note, target_note)

    def test_select_next_target_sets_sun_moon_altitude(self):
        """Test that targets carry the altitude of the sun and the moon."""
        self.configure_scheduler_for_test()

        self.driver.update_conditions()
        target = self.driver.select_next_target()

        assert self.driver.conditions.sun_alt != 0.0
        assert self.driver.conditions.moon_alt != 0.0
        assert target.observation["sunAlt"][0] == pytest.approx(
            self.driver.conditions.sun_alt
        )
        assert target.observation["moonAlt"][0] == pytest.approx(
            self.driver.conditions.moon_alt
        )

        # Make sure the values survive being written to and read from the
        # observation database, which is used to warm start the scheduler.
        self.driver.register_observation(target)
        registered_targets = self.driver.schema_converter.opsim2obs(
            filename=self.driver.observation_database_name,
        )
        for field in ("sunAlt", "moonAlt"):
            with self.subTest(field=field):
                assert registered_targets[field][0] == pytest.approx(
                    target.observation[field][0]
                )

    def test_select_next_target_fills_all_observation_fields(self):
        """Test that the driver fills all the fields in the observation.

        This loops over the fields defined by rubin_scheduler so it also
        catches new fields the driver does not know about.
        """
        self.configure_scheduler_for_test()
        cloud_extinction = 0.3
        self.setup_conditions_for_observation_fields(cloud_extinction)

        observation = self.driver.select_next_target().observation

        missing_fields = [
            name
            for name in observation.dtype.names
            if name not in OPTIONAL_OBSERVATION_FIELDS
            and (
                not observation[name][0]
                or (
                    observation.dtype[name].kind == "f"
                    and not isfinite(observation[name][0])
                )
            )
        ]

        assert missing_fields == []

    def test_select_next_target_observation_values(self):
        """Test the values the driver derives for the observation."""
        self.configure_scheduler_for_test()
        cloud_extinction = 0.3
        self.setup_conditions_for_observation_fields(cloud_extinction)

        target = self.driver.select_next_target()
        observation = target.observation

        assert observation["ID"][0] == observation["target_id"][0]
        assert observation["cloud_extinction"][0] == pytest.approx(cloud_extinction)
        assert observation["FWHM_500"][0] == self.raw_telemetry["seeing"]
        # Exposure plus shutter time.
        assert observation["visittime"][0] > observation["exptime"][0]
        assert observation["fivesigmadepth"][0] == pytest.approx(
            m5_flat_sed(
                observation["band"][0],
                observation["skybrightness"][0],
                observation["FWHMeff"][0],
                observation["exptime"][0] / observation["nexp"][0],
                observation["airmass"][0],
                nexp=observation["nexp"][0],
            )
            - cloud_extinction
        )
        # The simulator uses the same approximation; both parallactic angles
        # must agree to better than a degree, regardless of the convention
        # used for the wrap.
        delta_pa = observation["pa"][0] - observation["pseudo_pa"][0]
        assert abs((delta_pa + radians(180)) % radians(360) - radians(180)) < radians(1)

    def test_select_next_target_without_cloud_map(self):
        """Test that there is no cloud extinction without cloud maps."""
        self.configure_scheduler_for_test()
        self.driver.update_conditions()

        observation = self.driver.select_next_target().observation

        assert observation["cloud_extinction"][0] == 0.0
        assert observation["fivesigmadepth"][0] > 0.0

    def test_get_cloud_extinction_incomplete_map(self):
        """Test cloud extinction for maps with missing and outdated data."""
        self.configure_scheduler_for_test()
        self.setup_conditions_for_observation_fields(cloud_extinction=0.3)

        extinction_map = self.driver.conditions.cloud_maps.cloud_extinction_hparrays[0]
        hpid = int(self.driver.conditions.alt.argmax())

        extinction_map[hpid] = nan
        assert self.driver._get_cloud_extinction(hpid) == pytest.approx(0.3)

        extinction_map[:] = nan
        assert self.driver._get_cloud_extinction(hpid) == 0.0

        # Maps that are too old are ignored.
        extinction_map[:] = 0.3
        self.driver.conditions.cloud_maps.mjds[0] -= 1.0
        assert self.driver._get_cloud_extinction(hpid) == 0.0

    def setup_conditions_for_observation_fields(self, cloud_extinction):
        """Setup conditions such that no observation field should be zero.

        Parameters
        ----------
        cloud_extinction : `float`
            Extinction of the, uniform, cloud map (in magnitudes).
        """
        self.raw_telemetry["bulk_cloud"] = 0.1
        # The first target would otherwise have a valid id of zero.
        self.driver.scheduler.set_target_id_counter(100)
        # Vetoing targets because of clouds is not what is being tested, and
        # it fails in rubin_scheduler<4.6.3 for queue managers without basis
        # functions.
        self.driver.scheduler.queue_manager.check_clouds = False
        self.driver.update_conditions()
        self.driver.conditions.cloud_maps = CloudMap(nside_out=self.driver.nside)
        self.driver.conditions.cloud_maps.add_frame(
            full(self.driver.conditions.ra.size, cloud_extinction),
            mjd=self.driver.conditions.mjd,
        )

    def test_observed_target_does_not_allow_free_band_change(self):
        """Test that registering an observation does not cause the scheduler to
        interpret the next visit as a twilight transition.

        If the altitude of the sun is not set in the observation,
        StrictBandBasisFunction rewards changing bands on every visit.
        """
        self.configure_scheduler_for_test()

        # The simulation starts at sunrise, move back to full night, which is
        # when a missing sun altitude looks like a twilight transition.
        self.models["observatory_model"].reset()
        self.models["observatory_model"].update_state(
            self.start_time.unix - 4.0 * 60.0 * 60.0
        )
        self.driver.update_conditions()
        assert self.driver.conditions.sun_alt < radians(-18.0)

        target = self.driver.select_next_target()

        current_band = self.driver.conditions.current_band
        other_band = next(
            band
            for band in self.driver.conditions.mounted_bands
            if band != current_band
        )

        same_band_reward = StrictBandBasisFunction(bandname=current_band)
        other_band_reward = StrictBandBasisFunction(bandname=other_band)
        for basis_function in (same_band_reward, other_band_reward):
            basis_function.add_observation(target.observation)

        assert same_band_reward(self.driver.conditions) == 1.0
        assert other_band_reward(self.driver.conditions) == 0.0

    def test_select_next_target_with_cwfs(self):
        self.configure_scheduler_for_test_with_cwfs()

        self.driver.assert_survey_observing_script("BLOCK-1")

        targets = self.run_observations(register_observations=True)

        self.assertGreater(len(targets), 0)

        number_of_cwfs_targets = len(
            [
                target
                for target in targets
                if target.observation["science_program"][0] == "BLOCK-1"
            ]
        )

        registered_targets = self.driver.schema_converter.opsim2obs(
            filename=self.driver.observation_database_name,
        )

        self.assertGreaterEqual(number_of_cwfs_targets, 2)
        self.assertGreater(len(targets), number_of_cwfs_targets)

        for observed_target, registered_target in zip(targets, registered_targets):
            observed_ra, observed_dec, observed_note = (
                observed_target.observation["RA"][0],
                observed_target.observation["dec"][0],
                observed_target.observation["note"][0],
            )
            target_ra, target_dec, target_note = (
                registered_target["RA"],
                registered_target["dec"],
                registered_target["note"],
            )
            self.assertAlmostEqual(observed_ra, target_ra)
            self.assertAlmostEqual(observed_dec, target_dec)
            self.assertEqual(observed_note, target_note)

    def test_save_and_reset_from_file(self):
        self.configure_scheduler_for_test()

        # Save state of the scheduler
        filename = self.driver.save_state()

        self.files_to_delete.append(filename)

        # Run some observations
        targets_run_1 = self.run_observations(register_observations=False)

        self.driver.reset_from_state(filename)

        self.models["observatory_model"].reset()
        self.models["observatory_model"].update_state(self.start_time.unix)
        self.models["observatory_state"].set(
            self.models["observatory_model"].current_state
        )

        targets_run_2 = self.run_observations(register_observations=False)

        # Targets 1 and 2 should be equal
        self.assertEqual(len(targets_run_1), len(targets_run_2))

        for target_1, target_2 in zip(targets_run_1, targets_run_2):
            with self.subTest(target_1=target_1, target_2=target_2):
                self.assertEqual(f"{target_1}", f"{target_2}")

    def test_save_state_with_target_not_from_fbs(self):
        """Test saving the state when there are blocks added by users in the
        list of targets (OBS-2074).
        """
        self.configure_scheduler_for_test()

        fbs_targets = self.run_observations(register_observations=False)[:2]
        assert len(fbs_targets) == 2

        for targets_queue, expected_targets in (
            ([self.make_block_target()], []),
            ([fbs_targets[0], self.make_block_target(), fbs_targets[1]], fbs_targets),
        ):
            with self.subTest(n_targets=len(targets_queue)):
                filename = self.driver.save_state(targets_queue)
                self.files_to_delete.append(filename)

                with open(filename, "rb") as fp:
                    _, _, observations = pickle.load(fp)

                assert len(observations) == len(expected_targets)
                for observation, target in zip(observations, expected_targets):
                    assert int(observation["ID"]) == target.targetid
                    assert float(observation["RA"]) == target.ra_rad

    def test_register_observation_target_not_from_fbs(self):
        """Test that blocks added by users are not fed to the scheduler."""
        self.configure_scheduler_for_test()

        with unittest.mock.patch.object(
            self.driver.scheduler, "add_observation"
        ) as add_observation, unittest.mock.patch.object(
            self.driver.schema_converter, "obs2opsim"
        ) as obs2opsim:
            self.driver.register_observation(self.make_block_target())

        add_observation.assert_not_called()
        obs2opsim.assert_not_called()

    def make_block_target(self) -> DriverTarget:
        """Make a target like the ones created by the addBlock command."""
        return DriverTarget(
            observing_block=ObservingBlock(
                name="Test", program="BLOCK-1", constraints=[], scripts=[]
            )
        )

    def test_parse_observation_database(self):
        self.configure_scheduler_for_test()
        # self.files_to_delete.append(self.driver.observation_database_name)

        # Run some observations
        targets_run_1 = self.run_observations(register_observations=True)

        observations = self.driver.parse_observation_database(
            self.driver.observation_database_name
        )

        assert len(targets_run_1) == len(observations)

        for target, observation in zip(targets_run_1, observations):
            for item in [
                "RA",
                "dec",
                "mjd",
                "exptime",
                "filter",
                "rotSkyPos",
                "nexp",
                "airmass",
            ]:
                if isscalar(target.observation[item][0]):
                    assert target.observation[item][0] == pytest.approx(
                        observation.observation[item][0]
                    )
                else:
                    assert (
                        target.observation[item][0] == observation.observation[item][0]
                    )

    def configure_scheduler_for_test(self):
        self.config.feature_scheduler_driver_configuration["scheduler_config"] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "config", "fbs_config_good.py")
        )

        self.config.feature_scheduler_driver_configuration[
            "observation_database_name"
        ] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "fbs_test_observation_database")
        )

        self.files_to_delete.append(
            self.config.feature_scheduler_driver_configuration[
                "observation_database_name"
            ]
        )
        self.driver.configure_scheduler(self.config)

    def configure_scheduler_for_test_with_cwfs(self):
        self.config.feature_scheduler_driver_configuration["scheduler_config"] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "config", "fbs_config_good_with_cwfs.py")
        )

        self.config.feature_scheduler_driver_configuration[
            "observation_database_name"
        ] = (
            pathlib.Path(__file__)
            .parents[1]
            .joinpath("tests", "data", "fbs_test_observation_database_with_cwfs")
        )

        self.files_to_delete.append(
            self.config.feature_scheduler_driver_configuration[
                "observation_database_name"
            ]
        )

        self.driver.configure_scheduler(self.config)

    def run_observations(self, register_observations):
        return self.feature_scheduler_sim.run_observations(
            register_observations=register_observations
        )

    def tearDown(self):
        for filename in self.files_to_delete:
            if os.path.exists(filename):
                self.log.debug(f"Deleting: {filename}")
                os.remove(filename)
            else:
                self.log.warning(f"File not found: {filename}")


if __name__ == "__main__":
    unittest.main()
