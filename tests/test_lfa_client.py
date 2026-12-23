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

import os
import tempfile
import unittest
import unittest.mock

import h5py
import numpy as np
import pandas
from astropy.time import Time
from lsst.ts.scheduler import lfa_client
from lsst.ts.scheduler.lfa_client import DreamCloudMap, LFAClient


class TestLFAClient(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cwd = os.getcwd()
        self.tmp_dir = tempfile.TemporaryDirectory()
        os.chdir(self.tmp_dir.name)

        efd_client_patcher = unittest.mock.patch(
            "lsst_efd_client.EfdClient", autospec=False
        )
        self.addCleanup(efd_client_patcher.stop)
        efd_client_patcher.start()

        self.urls = [
            f"https://s3.example.org/lfa/DREAM/2026/12/15/cloud_map_{i:03d}.h5"
            for i in range(2)
        ]
        now = Time.now().datetime64
        self.efd_data = pandas.DataFrame(
            {"url": self.urls},
            index=pandas.DatetimeIndex([now, now], tz="UTC"),
        )

    def tearDown(self) -> None:
        os.chdir(self.cwd)
        self.tmp_dir.cleanup()

    async def test_retrieve_lfa_data_downloads_once(self) -> None:
        client = LFAClient(source="DREAM", delta_time=3600.0, efd_name="mock_efd")
        client.efd_client.select_time_series = unittest.mock.AsyncMock(
            return_value=self.efd_data
        )

        async def fake_retrieve_lfa_file(url, save_path):
            with h5py.File(save_path, "w") as f:
                f.create_dataset("clouds", data=np.zeros((2, 2)))

        with unittest.mock.patch.object(
            lfa_client,
            "retrieve_lfa_file",
            side_effect=fake_retrieve_lfa_file,
        ) as mock_retrieve:
            for _ in range(3):
                lfa_data = await client.retrieve_lfa_data()

        assert mock_retrieve.await_count == len(self.urls)
        assert set(lfa_data) == {url.rsplit("/", 1)[-1] for url in self.urls}
        assert all(isinstance(data, DreamCloudMap) for data in lfa_data.values())


if __name__ == "__main__":
    unittest.main()
